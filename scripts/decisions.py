#!/usr/bin/env python3
"""The decision record: every question greenlight puts to the user, the situation it was asked in, and the answer.

One JSON object per line in ~/.greenlight/decisions.jsonl. The answer is written into the question's own record:

    {"id", "ts", "via": "ping" | "chat" | "ask", "key", "kind", "question", "options": [...],
     "workspace", "repo", "role", "step", "owner", "mr", "mr_host",  # the workspace it's about, as of the last scan
     "workspaces": [{...}, ...],                           # only when it's about several: the fields above then hold what they share
     "answer", "answered", "answered_ns", "answer_via", "choice",  # choice: the option picked (its index), None if typed
     "closed",                                             # ended with no answer: "superseded", "dismissed" (the inbox's ✕) or "resolved: <why>"
     "proposal",                                           # autonomy.py's guess before it was asked: {choice, index, prob, tier, provider}; pings of a known kind only
     "outcome", "outcome_at"}                              # +24 h result: advanced | restuck | merged | removed | reverted | unknown

Who writes it: `greenlight.py ping` / `resolve` (pings), chat.py (the menubar chat's own questions, and every answer
that comes back through it: an inbox chip, a banner reply, a typed message), and `decisions.py hook`, SKILL.md's
PostToolUse hook on AskUserQuestion (question and answer at once).

    decisions.py list [--open] [--json]    # the record, oldest first
    decisions.py calibrate [--json]        # per kind: agreement rate and +24 h outcome rate, by P band
    decisions.py outcomes [--json]         # record +24 h outcomes for carried-out decisions (decisions.jsonl + autonomy.jsonl)
    decisions.py dismiss < {"text", "key", "ping"}   # the app's ✕ on an inbox question
    decisions.py hook < hook JSON          # Claude Code's PostToolUse payload for one AskUserQuestion call

Stdlib only, and it never imports greenlight.py (whose import reads config and may call the forge).
"""
import collections
import contextlib
import datetime
import fcntl
import hashlib
import importlib
import json
import math
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import phone_origin  # noqa: E402

from _gl import paths as _paths


_last_dynamic_state: Path | None = None


def _state() -> Path:
    override = globals().get("STATE")
    if override is not None:
        if override is _last_dynamic_state:
            globals().pop("STATE", None)
            return _paths.home()
        return override
    return _paths.home()


def __getattr__(name: str):
    global _last_dynamic_state
    if name == "STATE":
        p = _paths.home()
        _last_dynamic_state = p
        return p
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
FIELDS = ("workspace", "worktree_id", "repo", "forge", "branch", "role", "step", "owner", "mr", "mr_host", "_stale_forge", "goal", "sha", "target_branch")
# what the app sends for an answer to a ping: Greenlight.swift answer() and reply(to:)
REPLY = {"inbox": '(Replying to your question: "', "notification": '(Replying to your notification: "'}
_PING_ID_PAT = r"[A-Za-z0-9_.-]+"
REPLY_RE = re.compile(rf'\(Replying to your (?:question|notification)(?:@{_PING_ID_PAT})?: "(.*)"\)\n(.*)', re.S)
_PING_REPLY_HEAD_RE = re.compile(rf'^\(Replying to your (question|notification)(?:@({_PING_ID_PAT}))?: "')


def ping_reply_head(message: str) -> tuple[str, str | None, str] | None:
    """Parse a ping reply prefix into `(via, record_id_or_None, exact_prefix)`, or None."""
    m = _PING_REPLY_HEAD_RE.match(message or "")
    if not m:
        return None
    return ("inbox" if m[1] == "question" else "notification"), m[2], m[0]


def is_ping_reply(message: str) -> bool:
    """True when `message` begins with a ping reply prefix (with or without `@record_id`)."""
    return ping_reply_head(message) is not None

# Tier-1 decision action helpers & dependency-inversion hooks (breaks static cycle with asks/autonomy/fullsend).
LATE_SECS = 24 * 3600
TICK_OWN = ("tell", "fix", "verify", "accept", "fresh", "park")
TICK_KINDS = ("agent-stuck",)
_HOOKS: dict[str, Any] = {}


def register_hooks(**hooks: Any) -> dict[str, Any]:
    """Register or clear (None) runtime callbacks for Tier-2+ modules (asks, autonomy, fullsend)."""
    prev = {k: _HOOKS.get(k) for k in hooks}
    for k, fn in hooks.items():
        if fn is None:
            _HOOKS.pop(k, None)
        else:
            _HOOKS[k] = fn
    return prev


def _hook(name: str, mod_name: str, attr_name: str) -> Any:
    """Resolve an inverted callback, falling back to lazy module lookup when unregistered."""
    if name in _HOOKS:
        return _HOOKS[name]
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr_name)


def chosen(rec: dict[str, Any]) -> dict[str, Any] | None:
    """The act an answered record picked, or None (typed words, or a question with none)."""
    i = rec.get("picked")
    acts = rec.get("acts") or []
    return acts[i] if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(acts) else None


def by_tick(rec: dict[str, Any]) -> bool:
    """Whether the tick carries this answer out, so Chief must not."""
    act = chosen(rec)
    if act and str(rec.get("key") or "").startswith("@undo:") and act["id"] not in (*TICK_OWN, "leave"):
        return False
    return bool(act and (act["id"] in (*TICK_OWN, "leave") or (act["id"].startswith("o") and rec.get("kind") in TICK_KINDS)))


def file():
    return _state() / "decisions.jsonl"


_LOAD_LOCK = threading.Lock()
_LOAD_CACHE: tuple[tuple[str, int, int, int, int] | None, list[dict]] = (None, [])


def clear_cache():
    """Reset the in-process stat-keyed decisions.jsonl cache."""
    global _LOAD_CACHE
    with _LOAD_LOCK:
        _LOAD_CACHE = (None, [])


_BLANK = {"id": "", "ts": -1, "via": "", "workspace": None, "key": None, "kind": "", "question": "", "answer": None, "closed": None}  # what every reader expects; -1: no real time


def _whole(rec):
    """A record a hand edit left without a field or a real time, filled in; any other as it is (book() compares them)."""
    odd = {k: v for k, v in _BLANK.items() if v is not None and not isinstance(rec.get(k), int | float if k == "ts" else str)}
    return _BLANK | rec | odd if odd or not _BLANK.keys() <= rec.keys() else rec


def _load_uncached_with_raw(f):
    if not f.exists():
        return [], []
    records, raw_lines = [], []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            with contextlib.suppress(ValueError):  # an interrupted append must not hide earlier valid answers
                rec = json.loads(line)
                if isinstance(rec, dict) and (rec.get("id") or rec.get("key") or rec.get("question")):  # nor a stray scalar, list or empty line
                    records.append(_whole(rec))
                    raw_lines.append(line)
    return records, raw_lines


def _load_uncached(f):
    return _load_uncached_with_raw(f)[0]


def load():
    global _LOAD_CACHE
    f = file()
    try:
        st = f.stat()
    except OSError:
        return []
    key = (str(f), *diag.stat_key(f, st))
    with _LOAD_LOCK:
        if _LOAD_CACHE[0] == key:
            return [dict(r) for r in _LOAD_CACHE[1]]
    records = _load_uncached(f)
    with _LOAD_LOCK:
        _LOAD_CACHE = (key, records)
    return [dict(r) for r in records]


@contextlib.contextmanager
def _decisions_lock():
    st = _state()
    st.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(st, 0o700)
    with open(st / "decisions.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # a scan's ping and a chat answer can land together
        yield


def _append_records_locked(new_recs):
    """Append JSON lines to decisions.jsonl while holding _decisions_lock(), preserving 0600 mode and newline framing."""
    if not new_recs:
        return
    f = file()
    payload = "".join(json.dumps(r) + "\n" for r in new_recs).encode("utf-8")
    fd = os.open(f, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        size = os.lseek(fd, 0, os.SEEK_END)
        if size > 0:
            os.lseek(fd, size - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n":
                payload = b"\n" + payload
            os.lseek(fd, 0, os.SEEK_END)
        mv = memoryview(payload)
        written = 0
        while written < len(mv):
            n = os.write(fd, mv[written:])
            if n <= 0:
                raise OSError("short write appending decisions.jsonl")
            written += n
    finally:
        os.close(fd)
    with contextlib.suppress(OSError):
        os.chmod(f, 0o600)
    clear_cache()


def _append_records(new_recs):
    """Fast append-only write path for new decision records without reading or rewriting decisions.jsonl."""
    if not new_recs:
        return
    with _decisions_lock():
        _append_records_locked(new_recs)


def _write_book_locked(recs):
    tmp = file().with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in recs))
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    os.replace(tmp, file())
    clear_cache()


@contextlib.contextmanager
def book():
    """Every record, under a lock. What the caller leaves in the list is written back."""
    with _decisions_lock():
        f = file()
        existed = f.exists()
        recs, orig_raw = _load_uncached_with_raw(f)
        yield recs
        orig_n = len(orig_raw)
        if existed and len(recs) >= orig_n:
            prefix_json = [json.dumps(r) for r in recs[:orig_n]]
            if prefix_json == orig_raw:
                if len(recs) > orig_n:
                    _append_records_locked(recs[orig_n:])
                return
        _write_book_locked(recs)


def split_options(text):
    """("question", ["a", "b"]) from text ending in a line `Options: a | b`, as the app's splitOptions does."""
    lines = text.strip().split("\n")
    last = lines[-1].strip().strip("`")
    if not last.lower().startswith("options:"):
        return text.strip(), []
    return "\n".join(lines[:-1]).strip(), [o.strip() for o in last[8:].split("|") if o.strip()]


_ROW_STRS = ("id", "name", "path", "project", "forge", "branch", "goal", "card", "comment", "_stale_class")
_SUB_STRS = {
    "next": ("step", "owner", "action", "phase", "asked", "quota_agent"),
    "mr": ("ref", "state", "sha", "title", "role", "source_branch", "target_branch", "web_url", "threads_fingerprint"),
    "agent": ("state", "type"),
}
_NESTED_DICTS = {"mr": ("verify", ("phase", "verdict", "summary", "sha")), "agent": ("asking", ("kind",))}


def _finite_num(v):
    return not isinstance(v, bool) and (isinstance(v, int) or (isinstance(v, float) and math.isfinite(v)))


def _clean_sub(d, strs):
    if d is None:
        return None
    if not isinstance(d, dict):
        return {}
    return {k: (v if isinstance(v, str) else None) if k in strs else v for k, v in d.items()}


def clean_row(r):
    """Return a shallow copy of scan row `r` with wrong-typed fields in `_ROW_STRS`/`_SUB_STRS`/`_NESTED_DICTS`
    (plus `mr.threads`, `mr.verify.ts`, and `mr.verify.checked`) blanked so scan-row readers never crash on them."""
    if not isinstance(r, dict):
        return {}
    out = {k: (v if isinstance(v, str) else None) if k in _ROW_STRS else v for k, v in r.items()}
    for sec, strs in _SUB_STRS.items():
        if sec in out:
            sub = _clean_sub(out[sec], strs)
            if isinstance(sub, dict):
                if sec in _NESTED_DICTS and _NESTED_DICTS[sec][0] in sub:
                    nk, nstrs = _NESTED_DICTS[sec]
                    sub[nk] = _clean_sub(sub[nk], nstrs)
                if sec == "mr":
                    if "threads" in sub:
                        sub["threads"] = sub["threads"] if _finite_num(sub["threads"]) else None
                    if isinstance(ver := sub.get("verify"), dict):
                        if "ts" in ver:
                            ver["ts"] = ver["ts"] if _finite_num(ver["ts"]) else None
                        if "checked" in ver:
                            chk = ver["checked"]
                            ver["checked"] = (
                                [p for p in chk if isinstance(p, list | tuple) and len(p) == 2
                                 and isinstance(p[0], str) and (p[1] is None or _finite_num(p[1]))]
                                if isinstance(chk, list) else None
                            )
            out[sec] = sub
    return out


def scan():
    """(rows, whole) of the last scan. whole is False when some of it can't be read or an id repeats,
    so a workspace not in rows may still be there."""
    f = _state() / "last.json"
    try:
        raw = json.loads(f.read_text()) if f.exists() else {"rows": []}
    except (OSError, ValueError, RecursionError):
        return [], False
    raw_rows = raw.get("rows") if isinstance(raw, dict) else None
    if not isinstance(raw_rows, list):
        return [], False
    cleaned = [clean_row(r) for r in raw_rows if isinstance(r, dict)]
    ids = {r["id"] for r in cleaned if r.get("id") and r.get("name")}
    return cleaned, len(ids) == len(raw_rows)


def rows():
    return scan()[0]


def situation(r):
    """A scan row as the situation a question was asked in."""
    r = clean_row(r)
    mr, nxt = r.get("mr") or {}, r.get("next") or {}
    try:
        host = urllib.parse.urlsplit((mr.get("web_url") or "").strip()).hostname or ""
    except ValueError:
        host = ""
    return {"_stale_forge": bool(r.get("_stale_forge")), "mr_host": host,
            "workspace": r.get("name"), "worktree_id": r.get("id"), "repo": r.get("project"), "role": mr.get("role"),
            "step": nxt.get("step"), "owner": nxt.get("owner"), "mr": mr.get("ref"), "goal": r.get("goal"),
            "sha": mr.get("sha"), "target_branch": mr.get("target_branch"), "forge": r.get("forge"),
            "branch": r.get("branch")}


def situations(names=(), text="", infer_ws=True):
    """The scanned workspaces a question is about: the ones named (name or id), else the ones its text names."""
    scanned, whole = scan()
    by = {r["id"]: r for r in scanned if r.get("id")} | {r["name"]: r for r in scanned if r.get("name")}
    hit = [by[n] for n in names if isinstance(n, str) and n in by]
    if not hit and infer_ws and text and whole:  # a damaged scan may have lost the one meant and kept another repo's of its name
        # ponytail: a name counts when it stands alone in the text; a 3-letter workspace called "fix" would over-match
        hit = [r for r in scanned if r.get("name") and len(r["name"]) > 3
               and re.search(rf"(?<![\w/.-]){re.escape(r['name'])}(?![\w/-])", text)]
    return [situation(r) for r in {(r.get("id") or id(r)): r for r in hit}.values()]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


def _canon_kind(kind):
    """Canonical slugged kind (ci_green -> ci-green), or the original string if slugging would empty it."""
    if not isinstance(kind, str) or not kind:
        return kind
    return slug(kind) or kind


def kind_of(kind, key, sits):
    """The sort of question, so the same question asked twice can be told apart from a new one. Given, else guessed."""
    if kind:
        return slug(kind)
    if key and key.startswith("@"):  # @no-repo:acme/x, @held-merges, @ci-health-runs-20261025
        return re.sub(r"(-[\d.]+[a-z]?)+$", "", slug(re.split(r"[:!]", key[1:])[0])) or "other"
    steps = {s["step"] for s in sits if s.get("step")}
    return (slug(steps.pop()) or "other") if len(steps) == 1 else "other"


def choice(options, answer):
    low = [o.lower() for o in options]
    a = " ".join(answer.lower().split())
    return low.index(a) if a in low else None


def norm_options(options):
    """Normalised option labels for situation fingerprinting: lowercased, collapsed whitespace."""
    return tuple(" ".join(str(o).lower().split()) for o in (options or ()) if str(o).strip())


PUBLISH_KEY = re.compile(r":publish@[^:]+:[^:]+:")


def is_publish_key(key):
    """Whether `key` is a Full send publication hold key (`@stuck:<card>:publish@...`)."""
    return ":publish@" in str(key or "")


def situation_fingerprint(rec, ws=()):
    """Stable hash of a ping's situation: kind, worktree id(s), lifecycle step, and normalised options.
    Leaves out commit sha, card generation, and ephemeral ping keys except for publication gates."""
    kind = slug(rec.get("kind") or "") or "other"
    if rec.get("workspaces"):
        target: tuple = ("ws", tuple(sorted(str(w.get("worktree_id") or w.get("workspace") or "") for w in rec["workspaces"])))
    elif rec.get("worktree_id"):
        target = ("ws", (str(rec["worktree_id"]),))
    elif rec.get("workspace"):
        target = ("ws", (str(rec["workspace"]),))
    elif ws:
        target = ("ws", tuple(sorted(str(w) for w in ws if w)))
    elif rec.get("key") and not str(rec["key"]).startswith("@"):
        target = ("ws", (str(rec["key"]),))
    elif rec.get("key"):
        target = ("key", str(rec["key"]))
    else:
        target = ("q", " ".join(str(rec.get("question") or "").lower().split()))
    step = str(rec.get("step") or "")
    key = str(rec.get("key") or "")
    if PUBLISH_KEY.search(key):
        # The push gate consumes this exact key, even when the PR changes lifecycle steps.
        target = ("publish", key, *(rec.get(f) for f in ("worktree_id", "forge", "repo", "branch", "mr", "goal", "target_branch", "sha", "fs_generation")))
        step = ""
    opts = norm_options(rec.get("options"))
    raw = json.dumps([kind, target, step, opts], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _matching_pings(recs, fp):
    return [r for r in recs if r.get("via") == "ping" and (
        situation_fingerprint(r) if PUBLISH_KEY.search(str(r.get("key") or "")) else (r.get("situation") or situation_fingerprint(r))) == fp]


def _user_answered_streak(matching):
    """Consecutive user-answered records ending at the newest match (0 if the latest was unanswered or auto)."""
    n = 0
    for r in reversed(matching):
        if r.get("answer") is not None and r.get("answer_via") not in ("auto", "deadline"):
            n += 1
        else:
            break
    return n


def _dedupable(r, cut, *, mute_dismissed=True):
    """True when an existing ping record should absorb a repeat instead of creating a new record/banner.
    When mute_dismissed is False (callers that wait on an answer), dismissed/cleared records are not matched."""
    if not (bool(r) and r.get("answer") is None and r.get("closed") != "superseded"):
        return False
    if is_open(r):
        return True
    if not mute_dismissed and not str(r.get("closed") or "").startswith("resolved:"):
        return False
    return (r.get("closed_ts") or r.get("ts") or 0) > cut


def _update_matched_valid_while(latest, valid_while, *, still_open, reopened):
    """Refresh or attach `valid_while` on a matched ping without unmasking stale composed `acts`."""
    if reopened:
        if not isinstance(valid_while, dict) or not valid_while:
            latest.pop("valid_while", None)  # never keep stale pre-reopen predicates
            return
        if latest.get("acts"):
            refreshed = {k: v for k, v in valid_while.items() if k not in ("head_sha", "local_head_sha")}
            if latest.get("sha"):
                refreshed["head_sha"] = latest["sha"]
            if refreshed:
                latest["valid_while"] = refreshed
            else:
                latest.pop("valid_while", None)
            return
        latest["valid_while"] = dict(valid_while)
        return
    if (still_open and isinstance(valid_while, dict) and valid_while
            and not latest.get("acts") and not latest.get("user_reopened")):
        latest["valid_while"] = dict(valid_while)


def _next_attention_gen(rec):
    gen = rec.get("attention_gen")
    return (gen if isinstance(gen, int) and not isinstance(gen, bool) and gen > 0 else 0) + 1


def _restart_ping(rec):
    """Only reopening starts a new answer occurrence. Deadline refreshes reset attention alone."""
    rec["attention"] = None
    rec["answer_gen"] = rec["attention_gen"] = _next_attention_gen(rec)


def match_ping(text, key=None, ws=(), kind=None, window=24 * 3600, now=None, *, mute_dismissed=True, deadline=None, valid_while=None, infer_ws=True):
    """Match a ping against prior records by situation fingerprint.

    If the newest matching record is open or closed within `window` seconds without a user answer (and not
    superseded), update it in place (`asked` count, `last_ts`) and return {"deduped": True, ...}. A record
    auto-closed by `resolve` (not dismissed/cleared by the user) is re-opened in place so it stays answerable
    and its stale `attention` is cleared (with `attention_gen` bumped) so `attention.check()` can re-interrupt
    if it still blocks work. When `mute_dismissed` is False, dismissed/cleared records are ignored so
    callers waiting on an answer re-ask instead of stalling. Composed records (`acts`) keep their original `sha`
    so `asks.run_answers` catches stale head-specific buttons instead of executing them on a newer head.
    Otherwise return {"deduped": False, "repeat": <trailing user-answered streak>, "fp": <fingerprint>}."""
    cand = record(text, "ping", key, ws, kind, infer_ws=infer_ws)
    fp = situation_fingerprint(cand, ws=ws)
    now_ts = time.time() if now is None else now
    cut = now_ts - window
    snap = _matching_pings(load(), fp)
    if not snap or not _dedupable(snap[-1], cut, mute_dismissed=mute_dismissed):
        return {"deduped": False, "repeat": _user_answered_streak(snap), "fp": fp}
    with book() as recs:
        matching = _matching_pings(recs, fp)
        latest = matching[-1] if matching else None
        if latest is not None and _dedupable(latest, cut, mute_dismissed=mute_dismissed):
            still_open = is_open(latest)
            latest["asked"] = (latest.get("asked") or 1) + 1
            latest["last_ts"] = int(now_ts)
            latest.setdefault("situation", fp)
            old_key = latest.get("key")
            reopened = not still_open and str(latest.get("closed") or "").startswith("resolved:")
            if reopened:
                latest["closed"] = None
                latest.pop("closed_ts", None)
                latest.pop("user_reopened", None)
                _restart_ping(latest)
                if deadline:
                    latest["deadline"] = deadline
                else:
                    latest.pop("deadline", None)
                if key:
                    latest["key"] = key
            _update_matched_valid_while(latest, valid_while, still_open=still_open, reopened=reopened)
            if (still_open or reopened) and cand.get("sha") and not latest.get("acts"):
                latest["sha"] = cand["sha"]
            return {"deduped": True, "id": latest["id"], "asked": latest["asked"],
                    "open": still_open or reopened, "reopened": reopened,
                    "old_key": old_key, "key": latest.get("key"), "fp": fp,
                    "question": latest.get("question") or cand["question"],
                    "options": latest.get("shown") or latest.get("options") or cand["options"],
                    "deadline": latest.get("deadline")}
        return {"deduped": False, "repeat": _user_answered_streak(matching), "fp": fp}


def record(text, via, key=None, ws=(), kind=None, also="", infer_ws=True):
    """An unanswered record for a question just asked (not yet saved). also: more text that may name its workspaces."""
    question, options = split_options(text)
    sits = situations(ws, f"{question}\n{also}", infer_ws=infer_ws)
    now = time.time()
    rec = {"id": f"{time.time_ns():x}-{os.getpid():x}", "ts": int(now), "via": via, "key": key, "kind": kind_of(kind, key, sits),
           "question": question, "options": options}
    # one workspace: its situation. Several: what they share (the repo, the step), and each one's own under "workspaces"
    rec |= {f: (v.pop() if len(v := {s[f] for s in sits}) == 1 else None) for f in FIELDS}
    if is_publish_key(key) and rec.get("worktree_id"):
        gen_fn = _hook("fullsend_generation", "fullsend", "generation")
        rec["fs_generation"] = gen_fn({"id": rec["worktree_id"], "branch": rec.get("branch")})
    if len(sits) > 1:
        rec["workspaces"] = sits
    return rec | {"answer": None, "answered": None, "answer_via": None, "choice": None, "closed": None}


def is_open(r):
    return r["answer"] is None and not r["closed"]


def _same_ping(old, new, *, held=None):
    if old.get("workspaces") != new.get("workspaces"):
        return False
    if new.get("loop_snapshot") and old.get("owner") != new.get("owner"):
        # asking_holds flips an agent row's owner to "me" while a diagnostic is held, then back when cleared.
        if old.get("owner") == "agent" and new.get("owner") == "me" and held and _owns_key(old, held):
            new = new | {"owner": "agent"}
        elif old.get("owner") == "me" and new.get("owner") == "agent" and (not held or _owns_key(old, held)):
            new = new | {"owner": "me"}
    if any(old.get(f) != new.get(f) for f in (*FIELDS, "fs_generation")):
        return False
    if new.get("loop_snapshot"):
        # Retry wording and delivery keys can change while the same diagnostic is open.
        return all(old.get(f) == new.get(f) for f in ("kind", "loop_snapshot"))
    return old["key"] == new["key"] and old["question"] == new["question"] and old["options"] == new["options"]


def _owns_key(rec, key):
    return rec["key"] == key or key in rec.get("loop_keys", ())


def _reuse_loop(recs, rec, key, incoming=None):
    for other in recs:
        if other is rec or other["via"] != "ping" or not is_open(other):
            continue
        if (key and _owns_key(other, key)) or (incoming and _new_attempt(other, incoming)):
            other["closed"] = "superseded"
            other["closed_ts"] = int(time.time())
    if key and not _owns_key(rec, key):
        rec.setdefault("loop_keys", []).append(key)
    if recs[-1] is not rec:
        # fork_record searches newest first, including closed records on the acquired key.
        recs.remove(rec)
        recs.append(rec)
    return rec["id"]


def _new_attempt(old, new):
    before, after = old.get("loop_snapshot"), new.get("loop_snapshot")
    return (before and after and old.get("worktree_id") and old["worktree_id"] == new.get("worktree_id")
            and (any(before.get(k) != after.get(k) for k in ("attempts", "failed"))
                 or before.get("step") == after.get("step") and any(before.get(k) != after.get(k) for k in ("count", "limit"))))


def _pending_loop(r, rec, *, held=None):
    """A queued Park or fresh launch owns an unchanged diagnostic until the tick claims it."""
    if not (r.get("loop_snapshot") and r.get("answered") and not r.get("did") and not r.get("closed")):
        return False
    return (time.time() - r["answered"] <= LATE_SECS and _same_ping(r, rec, held=held)
            and (chosen(r) or {}).get("id") in ("park", "fresh"))


def _emit_outbox(ev: dict[str, Any]) -> bool:
    """Append an event to outbox.jsonl without importing greenlight.py. Returns True on success."""
    state = _state()
    try:
        state.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(state, 0o700)
        path = state / "outbox.jsonl"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab+") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell():
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    fh.write(b"\n")
            fh.write((json.dumps({"ts": int(time.time())} | ev) + "\n").encode())
        return True
    except OSError as exc:
        diag.event("decisions", op="outbox", **diag.failure(exc))
        return False


def _retire_outbox(
    rec_id: str,
    reason: str,
    *,
    answered: str | None = None,
    dismissed: bool = False,
    superseded: bool = False,
    superseded_by: str | None = None,
    chat: str | None = None,
) -> bool:
    """Broadcast a record's closure/answer on outbox.jsonl so every surface and client retires it."""
    if not rec_id:
        return False
    ev: dict[str, Any] = {"resolve_record": rec_id, "reason": reason}
    if answered is not None:
        ev["answered"] = answered
    if dismissed:
        ev["dismissed"] = True
    if superseded:
        ev["superseded"] = True
    if superseded_by:
        ev["superseded_by"] = superseded_by
    if chat:
        ev["chat"] = chat
    return _emit_outbox(ev)


def _chat_asking_paragraph(text: str) -> str:
    """Return the asking paragraph with whitespace collapsed, preserving every symbol."""
    raw = (text or "").strip()
    if not raw:
        return ""
    paras = [p.strip() for p in re.split(r"\n\s*\n+", raw) if p.strip()]
    for para in reversed(paras):
        if "?" in para:
            return " ".join(para.split())
    return " ".join((paras[-1] if paras else raw).split())


def same_chat_question(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """True only when full question text, asking paragraph, and options match verbatim after collapsing whitespace."""
    text_a = " ".join(str(old.get("question") or "").split())
    text_b = " ".join(str(new.get("question") or "").split())
    if not text_a or text_a != text_b:
        return False
    para_a = _chat_asking_paragraph(str(old.get("question") or ""))
    para_b = _chat_asking_paragraph(str(new.get("question") or ""))
    opts_a = tuple(" ".join(str(o).split()) for o in (old.get("options") or ()) if str(o).strip())
    opts_b = tuple(" ".join(str(o).split()) for o in (new.get("options") or ()) if str(o).strip())
    return bool(para_a and para_a == para_b and opts_a == opts_b)


def _supersede_chat_duplicates(recs: list[dict[str, Any]], target: dict[str, Any], *, reason: str = "superseded") -> list[str]:
    """Close any other open chat question in the same chat that asks the exact same question as `target`."""
    closed_ids: list[str] = []
    now_ts = int(time.time())
    chat = target.get("chat")
    for r in recs:
        if r is target or r.get("via") != "chat" or r.get("chat") != chat or not is_open(r):
            continue
        if same_chat_question(r, target):
            r["closed"] = reason
            r["closed_ts"] = now_ts
            if reason == "superseded":
                r["superseded_by"] = target["id"]
            closed_ids.append(r["id"])
    return closed_ids


def _answered_at(r: dict[str, Any]) -> float:
    ns = _num(r.get("answered_ns"))
    if ns is not None and ns > 0:
        return ns / 1_000_000_000.0
    return _num(r.get("answered")) or 0.0


def chat_already_answered(text: str, *, chat: str | None = None, since: float,
                          exclude_id: str | None = None, ws: tuple[str, ...] | list[str] = ()) -> bool:
    """True when the exact same chat question (text, asking paragraph, and options) was already answered at or after `since`."""
    probe = record(text, "chat", ws=ws, infer_ws=False) | ({"chat": chat} if chat else {})
    for r in load():
        if (r.get("via") == "chat" and r.get("chat") == chat and r.get("answer") is not None
                and (not exclude_id or r.get("id") != exclude_id)
                and _answered_at(r) >= since and same_chat_question(r, probe)):
            return True
    return False


def _find_recorded_ping_answer(recs: list[dict[str, Any]], question: str, ans_text: str) -> dict[str, Any] | None:
    return next((r for r in reversed(recs) if r.get("via") == "ping" and r.get("question") == question and r.get("answer") == ans_text), None)


def _publish_recorded_ping_retirement(rec_id: str, ans_text: str, reason: str = "answered") -> bool:
    """Emit resolve_record under the decisions lock, marking `retired` only after outbox append succeeds."""
    with book() as recs:
        prior = next((r for r in reversed(recs) if r.get("id") == rec_id), None)
        if prior is None or prior.get("retired"):
            return False
        if not _retire_outbox(rec_id, reason, answered=ans_text):
            return False
        prior["retired"] = True
    return True


def _ping_by_id(recs: list[dict[str, Any]], rec_id: str) -> dict[str, Any] | None:
    return next((x for x in reversed(recs) if x.get("via") == "ping" and x.get("id") == rec_id), None)


def _quoted_body(message: str, prefix: str, rec: dict[str, Any]) -> str | None:
    """Return stripped answer text when `message` quotes `rec["question"]` after `prefix`, else None."""
    head = f'{prefix}{rec["question"]}")'
    if message == head:
        return ""
    expected = f"{head}\n"
    return message[len(expected):].strip() if message.startswith(expected) else None


def _recorded_ping_match(recs: list[dict[str, Any]], message: str, prefix: str, rec_id: str | None) -> tuple[dict[str, Any], str] | None:
    """Find an already-answered ping matching `message` (exact `id` when `rec_id` is given)."""
    if rec_id is not None:
        r = _ping_by_id(recs, rec_id)
        if r is None or r.get("answer") is None:
            return None
        ans_text = _quoted_body(message, prefix, r)
        return (r, ans_text) if ans_text and r.get("answer") == ans_text else None
    m = REPLY_RE.fullmatch(message)
    if not m or not m[2].strip():
        return None
    ans_text = m[2].strip()
    prior = _find_recorded_ping_answer(recs, m[1], ans_text)
    return (prior, ans_text) if prior is not None else None


def retire_delivered_ping(message: str) -> str | None:
    """Emit resolve_record once when Chief starts acting on a ping answer that deliver() already recorded."""
    body = reply_of(message)
    head = ping_reply_head(body)
    if not head:
        return None
    _, rec_id, prefix = head
    hit = _recorded_ping_match(load(), body, prefix, rec_id)
    if hit is None:
        return None
    prior, ans_text = hit
    if prior.get("retired"):
        return None
    rec_id_str = str(prior["id"])
    return rec_id_str if _publish_recorded_ping_retirement(rec_id_str, ans_text) else None


def _ask_chat_record(rec, chat):
    """Persist a chat question, superseding any open duplicate in the same chat."""
    with book() as recs:
        superseded = _supersede_chat_duplicates(recs, rec)
        recs.append(rec)
    for old_id in superseded:
        _retire_outbox(old_id, "superseded", superseded=True, superseded_by=rec["id"], chat=chat)
    return rec["id"]


def _refresh_same_ping(r, rec, extra, proposal):
    """Update an already-open matching ping record in place under `book()`."""
    if (r.get("attention") or "attention" not in r) and (
            r.get("kind") != rec["kind"] or r.get("deadline") or (extra or {}).get("deadline")):
        # the app drops its interrupt too: weigh it afresh. An unset one may be inherited (attention.sent): None ends that
        r["attention"], r["attention_gen"] = None, _next_attention_gen(r)
    if r.get("kind") != rec["kind"]:
        r["kind"], r["situation"] = rec["kind"], rec["situation"]  # match_ping finds it by its kind now, not the old one
    # this asking's answers and writer's confidence, which run_answers and the audit read; raw stays the first caller's,
    # which orchestrate._open_question_matches compares (asks.write_for asks again with the written text)
    r.update({f: v for f, v in (extra or {}).items() if f != "raw"})
    if proposal:
        r["proposal"] = proposal
    else:
        r.pop("proposal", None)
    if not (extra and extra.get("deadline")):
        r.pop("deadline", None)
    return r["id"]


def _asked_ping_locked(recs, rec, via, key, extra, proposal, held, guard):
    """Apply `asked()` for a ping/loop record under `book()`; returns record id or None when `guard` rejects."""
    if guard is not None and not guard(recs):
        return None
    for r in recs:
        if via == "ping" and rec.get("loop_snapshot") and r["via"] == via and _pending_loop(r, rec, held=held):
            return _reuse_loop(recs, r, key, rec)
        if not is_open(r) or r["via"] != via:
            continue
        if via == "ping" and _same_ping(r, rec, held=held):
            return _reuse_loop(recs, r, key, rec) if rec.get("loop_snapshot") else _refresh_same_ping(r, rec, extra, proposal)
        if via == "ping" and (_new_attempt(r, rec) or (key and _owns_key(r, key)) or (key is None and r["key"] is None and r["question"] == rec["question"])):
            r["closed"] = "superseded"
            r["closed_ts"] = int(time.time())
    # Inbox replies quote the question alone. Leave the original quote bound to its record.
    if rec.get("loop_breaker") and any(r["question"] == rec["question"] for r in recs):
        rec["question"] += f'\n\nDiagnostic {rec["id"]}'
    recs.append(rec)
    return rec["id"]


def asked(text, via="ping", key=None, ws=(), kind=None, chat=None, proposal=None, infer_ws=True, extra=None, guard=None):
    """Greenlight asked something. Returns the record's id (or None if `guard` rejected under lock). A newer ping on the
    same key supersedes the open one; distinct chat questions remain independently answerable while a repeated chat question
    supersedes its earlier open copy. The same open ping asked again isn't recorded twice.
    chat: which chat asked (chat.py's CHAT_DIR name, a second L1 window's); None: the main one."""
    rec = record(text, via, key, ws, kind, infer_ws=infer_ws) | ({"chat": chat} if chat else {}) | ({"proposal": proposal} if proposal else {}) | (extra or {})
    if via == "ping":
        rec.setdefault("situation", situation_fingerprint(rec, ws=ws))
        rec.setdefault("asked", 1)
        rec.setdefault("last_ts", rec["ts"])
        rec.setdefault("repeat", 0)
    if via == "chat" and not rec.get("loop_breaker"):
        return _ask_chat_record(rec, chat)
    if via != "ping" and not rec.get("loop_breaker"):
        _append_records([rec])
        return rec["id"]
    wid = rec.get("worktree_id")
    held = (next((_dict(r.get("next")).get("asked") for r in rows() if r.get("id") == wid), None)
            if via == "ping" and rec.get("loop_snapshot") and wid else None)
    with book() as recs:
        return _asked_ping_locked(recs, rec, via, key, extra, proposal, held, guard)


def backfilled_goal(worktree_id, mr_ref, goal, repo=None, forge=None):
    """Keep questions asked during a goal-less scan attached to its generated MR goal."""
    def matches(t, parent):
        return t.get("worktree_id") == worktree_id and t.get("mr") == mr_ref and t.get("goal") == "" and \
            (repo is None or t.get("repo", parent.get("repo")) == repo) and \
            (forge is None or t.get("forge", parent.get("forge")) == forge)
    if not any(any(matches(t, r) for t in [r] + (r.get("workspaces") or [])) for r in load()):
        return
    with book() as recs:
        for r in recs:
            targets = [r] + (r.get("workspaces") or [])
            for t in targets:
                if matches(t, r):
                    t["goal"] = goal


def _pick(r, text):
    """A question asks.py wrote: which of the answers it showed this is. `choice` stays the caller's own option, None for any other."""
    if r.get("acts"):
        r["picked"] = choice(r["shown"], text)
        act = r["acts"][r["picked"]]["id"] if r["picked"] is not None else ""
        r["choice"] = int(act[1:]) if act[:1] == "o" and act[1:].isdigit() else None
    return r


def settle(r, text, via, now=False, *, at=None, enqueue=True):
    """Record the answer. now: its workspace's micro-tick is due at once (deliver: the tick carries it out), not debounced."""
    if enqueue:
        with contextlib.suppress(Exception):  # while it's still open: one parked that this question brought back stays back
            import parking  # noqa: PLC0415
            parking.question_answered(r)
    t = time.time() if at is None else float(at)  # answered_ns orders answers within one second (tasks.py: an answer just after a task starts)
    ns = int(t) * 1_000_000_000 + round((t - int(t)) * 1_000_000_000)
    r.update(answer=text, answered=ns // 1_000_000_000, answered_ns=ns, answer_via=via, choice=choice(r["options"], text),
             closed=None)
    r.pop("device", None)  # the phone that answered it before it was reopened; land() names this answer's
    r.pop("chief", None)
    _pick(r, text)
    if r.get("via") == "ping" and not is_publish_key(r.get("key")) and not r.get("answered_head") and by_tick(r):
        pred = r.get("valid_while") if isinstance(r.get("valid_while"), dict) else {}
        if pred.get("local_head_sha"):
            r["answered_head"] = pred["local_head_sha"]
        elif r.get("worktree_id"):
            row = next((x for x in rows() if x.get("id") == r["worktree_id"]), None)
            path = (row or {}).get("path")
            if path and (Path(path) / ".git").exists():
                with contextlib.suppress(Exception):
                    import ping_validity  # noqa: PLC0415
                    if sha := ping_validity.local_head_sha(path):
                        r["answered_head"] = sha
    if not enqueue:
        return
    with contextlib.suppress(Exception):  # an answer moves its workspace within a minute, not at the next scheduled tick
        import microtick  # noqa: PLC0415 - stdlib + diag only, like this module
        if not microtick.orchestrator_enabled():
            return
        ids = {w.get("worktree_id") for w in [r, *(r.get("workspaces") or [])]} - {None}
        for row in rows():
            if row.get("id") in ids and row.get("path"):  # greenlight answering itself counts toward CHAIN_MAX
                microtick.enqueue(row["path"], "auto_answer" if via in ("auto", "deadline") else "answer", blocking=now, immediate=now)


def undo_answer(r: dict[str, Any]) -> None:
    """Undo a recorded answer that was never acted on, returning the record to open."""
    r.update(answer=None, answered=None, answer_via=None, choice=None)
    for k in ("answered_ns", "answered_head", "chief", "device", "answer_seen", "picked", "retired"):
        r.pop(k, None)
    if r.get("via") == "ping":
        _restart_ping(r)


def emit_revoked_reopen(rec: dict[str, Any]) -> bool:
    """Tell screens to reopen a ping whose phone answer was undone before Chief took it."""
    ev: dict[str, Any] = {
        "reopen": str(rec.get("key") or ""),
        "record": rec["id"],
        "revoked": True,
        "question": str(rec.get("question") or ""),
        "options": list(rec.get("shown") or rec.get("options") or []),
        "ts": int(time.time()),
    }
    if rec.get("key"):
        ev["key"] = rec["key"]
    ws = [str(w["workspace"]) for w in (rec.get("workspaces") or []) if isinstance(w, dict) and w.get("workspace")]
    if not ws and rec.get("workspace"):
        ws = [str(rec["workspace"])]
    if ws:
        ev["ws"] = ws
    if raw_kind := rec.get("kind"):
        kind_slug = slug(str(raw_kind))
        ev["ping_kind"] = kind_slug if kind_slug in diag.KNOWN_KINDS else "custom"
    if rec.get("deadline"):
        ev["deadline"] = rec["deadline"]
    return _emit_outbox(ev)


def _follow_superseded_chat(recs, rec, chat):
    """Follow a superseded chat record's `superseded_by` chain to an exact-match open successor in the same chat."""
    by_id = {r.get("id"): r for r in recs if r.get("via") == "chat" and r.get("chat") == chat}
    seen: set[str] = set()
    cur = rec
    while cur is not None and not is_open(cur) and cur.get("closed") == "superseded":
        nxt_id = cur.get("superseded_by")
        if not isinstance(nxt_id, str) or nxt_id in seen:
            return None
        seen.add(nxt_id)
        cur = by_id.get(nxt_id)
    if cur is None or not is_open(cur) or not same_chat_question(rec, cur):
        return None
    return cur


def _quotes(quoted, rec):
    """Whether the app's text of a question is this record's. The app has the whole reply that asked, the record only its last
    paragraphs or 1000 characters (chat.py asked_question), and the two may space it differently."""
    words = rec["question"].split()
    said = quoted.rsplit(None, len(words)) if words else quoted.split()
    above = said.pop(0) if len(said) > len(words) > 0 else ""
    if said == words and (not above or re.match(r"\s*\n\s*\n", quoted[len(above):])):
        return True  # all of it, or whole paragraphs above it: half its sentence is another question
    # cut short, maybe inside a word; the options count too, and a few characters go as they are split off
    cut = len(rec["question"]) + sum(len(o) + 3 for o in rec.get("options") or []) >= 950
    return cut and len(said) == len(words) and said[1:] == words[1:] and said[0].endswith(words[0])


def _card_answer(message, start, rec):
    """What a reply says under this record's question, quoted from `start`, else None. The quote may hold quotes and newlines itself."""
    far = 4 * len(rec["question"]) + 1000  # its end is enough: a long message with many ends isn't read whole for each
    for end in re.compile(r'"\)\n').finditer(message, start):
        if _quotes(message[max(start, end.start() - far):end.start()], rec):
            return message[end.end():].strip() or None
    return None


def chat_reply_target(message, recs=None, chat=None):
    """Find the exact open chat card named by a reply, including repeated wording and superseded successors."""
    match = re.search(r'(?m)^\(Replying to your chat question #(\d{1,5})(?:@([0-9a-f]+-[0-9a-f]+))?: "', message)
    if not match:
        return None
    if recs is None:
        recs = load()
    if match[2]:
        named = next((r for r in recs if r.get("via") == "chat" and r.get("chat") == chat and r.get("id") == match[2]), None)
        answer = _card_answer(message, match.end(), named) if named else None
        if named is None or answer is None:
            return None
        target = named if is_open(named) else _follow_superseded_chat(recs, named, chat)
        return (target, answer) if target is not None else None
    waiting = [r for r in recs if r["via"] == "chat" and is_open(r) and r.get("chat") == chat]
    candidates = [(r, message[match.start() + len(head):].strip()) for r in waiting
                  if message.startswith(head := f'{match[0]}{r["question"]}")\n', match.start())
                  and message[len(head) + match.start():].strip()]
    index = int(match[1]) - 1
    return candidates[index] if 0 <= index < len(candidates) else None


def _quoted(message, prefix, recs, rec_id=None):
    """(record, answer) of the unanswered ping a reply quotes, or None."""
    if rec_id is not None:
        r = _ping_by_id(recs, rec_id)
        if r is None or not is_open(r):
            return None
        ans = _quoted_body(message, prefix, r)
        return (r, ans) if ans else None
    pings = [r for r in recs if r["via"] == "ping" and r["answer"] is None]
    # the question is quoted whole and may itself hold quotes and newlines: match it against what was asked
    for r in sorted(pings, key=lambda r: (is_open(r), r["ts"]), reverse=True):  # an open one first, then a closed one answered late
        if ans := _quoted_body(message, prefix, r):
            return r, ans
    return None


DRAGGED_HEAD = "The user dragged these workspaces from the dashboard into the chat; this message is about them:\n"
BUTTON = "(Greenlight's button, not typed by the user"  # DashboardBridge.swift askChief: Diagnose, Ask Chief…, Change…


def reply_of(message):
    """A chat message without the app's own notes above a reply ("(Greenlight, not typed by the user: …)" lines: where the user
    was, voice, dragged workspaces). Only those: a reply quoted further down (pasted, an agent's words) is no answer."""
    text = message.strip()
    while True:
        end = "\n\n" if text.startswith(DRAGGED_HEAD) else "\n" if text.startswith(("(Greenlight", "(Voice mode: ")) else None
        if end is None or end not in text:
            return text
        text = text.partition(end)[2].lstrip("\n")


def button_prompt(message):
    """True for a dashboard button's prompt to Chief: the user's click, but never their answer to an open question."""
    return BUTTON in message.strip().removesuffix(reply_of(message))


def open_chat(chat, recs=None):
    """One chat's open questions, oldest first. Another window's Chief asked its own."""
    return [r for r in (load() if recs is None else recs) if r.get("via") == "chat" and is_open(r) and r.get("chat") == chat]


def chat_pick(message, recs=None, chat=None):
    """(question, answer) when a message clearly answers one of this chat's open questions: a reply on its card, or, typed or
    spoken, exactly an option of the newest one (any case or closing punctuation, but "Merge it?" asks back). Anything else is for
    Chief to mark."""
    message = reply_of(message)
    if re.search(r'(?m)^\(Replying to your chat question #', message):
        return chat_reply_target(message, recs, chat)
    message = message.partition("\n\nAPPROVED RUN:")[0]
    plain = lambda t: " ".join(t.lower().split()).rstrip(" .!,;:")
    waiting = open_chat(chat, recs) if plain(message) else []
    option = next((o for o in waiting[-1].get("options") or [] if plain(o) == plain(message)), None) if waiting else None
    return (waiting[-1], option) if option else None


def _said(act):
    return f"{act['label']}: {act['does']}" if act.get("does") else f"{act['label']}: noted."


def _stale_diagnostic(rec):
    """Chief has no run_answers tick to validate the diagnostic before an answer resets the budget."""
    if not rec.get("loop_breaker"):
        return None
    check_fn = _hook("still_current", "asks", "_still_current")
    try:
        check_fn({"id": rec.get("worktree_id"), "branch": rec.get("branch"), "goal": rec.get("goal"),
                  "next": {"step": rec.get("step")}, "mr": {"sha": rec.get("sha")},
                  "_loop_snapshot": rec.get("loop_snapshot", {})})
    except Exception as exc:
        if type(exc).__name__ == "StaleAnswer":
            return str(exc)
        raise
    return None


def _apply_promotion_reply(r, answer, via):
    """Apply a promotion or demotion option pick in place under decisions.book(). Returns (said, close_never_kind) or None."""
    rk = r.get("kind")
    if rk not in ("promotion", "demotion") or not isinstance(r.get(rk), dict):
        return None
    c = choice(r.get("options") or (), answer)
    if c is None:
        return None
    if r["answer"] is not None and r.get("did") == "done":
        said = _hook("promotion_said", "autonomy", "promotion_said")(rk, r[rk], c)
        if said is None:
            return None
        return said, _hook("promotion_never_kind", "autonomy", "promotion_never_kind")(rk, r[rk], c)
    if r.get("did"):
        return None
    said, never_kind = _hook("apply_promotion_choice", "autonomy", "apply_promotion_choice")(
        r[rk], c, rec_kind=rk, record_id=r.get("id")
    )
    if said is None:
        return None
    if r["answer"] is None:
        settle(r, answer, via, now=False)
    r["did"], r["did_at"] = "done", int(time.time())
    return said, never_kind


def _finish_promotion(promo_done):
    """Post-lock cleanup after a promotion/demotion option pick: close sibling open promotions if 'never' was picked."""
    rid, said, never_kind = promo_done
    if never_kind:
        _hook("close_open_promotions", "autonomy", "close_open_promotions")(never_kind, exclude_id=rid)
    return rid, said


def deliver(message):
    """The app's answer to a ping, recorded before any chat turn so the dashboard hears at once what became of it:
    {"did": "tick", "said", "agent"}: the tick carries it out, due now (agent: an agent gets work from it); {"did": "chief"}: Chief
    acts on it, so the app sends it to the chat as well (recorded already unless it isn't a ping's); {"did": "stale", "why"}: not
    recorded, that question no longer stands. Its head and goal are checked again when the tick carries it out (asks.run_answers)."""
    if phone_origin.here():  # the phone's answers come through phone_answers.py, which holds what the Mac must answer
        return {"did": "held", "why": phone_origin.WHY}
    message = reply_of(message)
    head = ping_reply_head(message)
    via, rec_id, prefix = head if head else (None, None, None)

    def find(recs):
        if not via or prefix is None:
            return {"did": "chief"}
        if rec_id is not None:
            r = _ping_by_id(recs, rec_id)
            if r is None:
                return {"did": "stale", "why": "that question is no longer open"}
            answer = _quoted_body(message, prefix, r)
            if answer is None:
                return {"did": "stale", "why": "the question changed"}
            return (r, answer) if answer else {"did": "stale", "why": "empty answer"}
        hits = [r for r in recs if r["via"] == "ping" and message.startswith(f'{prefix}{r["question"]}")\n')]
        r = max(hits, key=lambda r: (is_open(r), r["ts"]), default=None)  # an open one first, then the newest
        answer = message[len(f'{prefix}{r["question"]}")\n'):].strip() if r else ""
        return (r, answer) if r and answer else {"did": "chief"}  # a chat question's, or one asked before its record: Chief's turn records it (heard)
    return land(find, via)


def _too_late(r, answer, device):
    """Why this answer can't be recorded any more, or None (also for a retry of the one that was)."""
    if r["answer"] is not None and (r["answer"] != answer or r.get("device") != device or r.get("answer_via") in ("auto", "deadline")):
        return "it was already carried out by deadline default" if r.get("answer_via") == "deadline" else "it was already answered"
    if r["answer"] is None and r["closed"]:
        return str(r["closed"]).removeprefix("resolved: ")
    return "it was closed before you answered" if r.get("did") == "late" else None


def _settle_open(r, answer, via, device, relay):
    """Under book() lock: settle an open record (or accept a retry) and return (early_result, act, tick, drain)."""
    import microtick  # noqa: PLC0415
    enabled = microtick.orchestrator_enabled()
    can_tick = by_tick(_pick(dict(r), answer))
    if relay and r["answer"] is not None:
        tick = can_tick and not r.get("chief")  # a retry: what the first try decided stands, whatever was turned on or off since
    else:
        tick = can_tick and enabled
    if r["answer"] is None and not tick and (why := _stale_diagnostic(r)):
        return {"did": "stale", "why": why}, None, False, False
    if relay and r["answer"] is None and not tick and (why := relay(r, answer)):
        return {"did": "held", "why": why}, None, False, False
    if r["answer"] is None:  # else a retry of what's recorded: it stands, and runs once (run_answers claims it)
        settle(r, answer, via, now=tick)
        if device:
            r["device"] = device
        if relay and not tick:
            r["chief"] = {"state": "waiting"}
    return None, chosen(r), tick, tick and enabled


def land(find, via, device=None, *, relay=None, shown=None):
    """Record an answer and say what became of it (deliver's results). find(records) -> (record, answer), or the result itself when
    there's nothing to record; it runs under the lock, so what it checks still holds when the answer is written.
    device: the paired phone it came from (phone_answers.py), None for the Mac app: the same words from another device are
    late, not a retry, or both would have Chief act on them. relay: nobody sends this answer to a chat, so one for Chief is marked
    `chief` for phone_chief.relay to hand over; and it never applies a promotion, which is answered on the Mac. It is a function,
    relay(record, answer) -> why Chief may not have it, or None: the orchestrator can go off after find() took a tick for granted."""
    promo_done = None
    act, tick, drain = None, False, False
    reason = "answered on your phone" if device else "answered"
    with book() as recs:
        found = find(recs)
        if isinstance(found, dict):
            return found
        r, answer = found
        if why := _too_late(r, answer, device):
            return {"did": "stale", "why": why}
        if not relay and (promo := _apply_promotion_reply(r, answer, via)) is not None:
            promo_done = (r["id"], promo[0], promo[1])
        if promo_done is None:
            first = r["answer"] is None
            early, act, tick, drain = _settle_open(r, answer, via, device, relay)
            if early is not None:
                return early
            if first and shown is not None:
                r["answer_seen"] = shown
    if promo_done is not None:
        rid, said = _finish_promotion(promo_done)
        _retire_outbox(rid, reason, answered=answer)
        return {"did": "tick", "id": rid, "said": said, "agent": False}
    if not tick:
        if relay:  # the Mac app's own is retired when its chat turn starts; on a retry too, the first try may have died before this line
            _publish_recorded_ping_retirement(r["id"], answer, reason)
        return {"did": "chief", "id": r["id"]}
    _retire_outbox(r["id"], reason, answered=answer)
    if drain:
        with contextlib.suppress(Exception):
            import auto  # noqa: PLC0415
            auto.drain_microticks()  # the tick that carries it out starts now, not at the next minute's timer
    return {"did": "tick", "id": r["id"], "said": _said(act), "agent": (act or {}).get("id") in ("tell", "fix", "verify", "fresh")}


def tick_answer(message):
    """A reply that picks an answer the orchestrator's tick carries out: recorded here, and what it does returned for the chat to
    say, so no Chief turn acts on it as well. None: a reply for Chief (typed words, a kind the tick doesn't read, no orchestrator)."""
    import microtick  # noqa: PLC0415
    message = reply_of(message)
    head = ping_reply_head(message)
    if not head or phone_origin.here():
        return None
    via, rec_id, prefix = head
    promo_done = None
    settled_id = settled_ans = None
    with book() as recs:
        hit = _quoted(message, prefix, recs, rec_id=rec_id)
        if not hit or not is_open(hit[0]):
            return None
        if (promo := _apply_promotion_reply(hit[0], hit[1], via)) is not None:
            promo_done = (hit[0]["id"], promo[0], promo[1])
            settled_ans = hit[1]
        else:
            if not microtick.orchestrator_enabled() or not by_tick(_pick(dict(hit[0]), hit[1])):
                return None
            settle(hit[0], hit[1], via)
            settled_id, settled_ans = hit[0]["id"], hit[1]
            act = chosen(hit[0])
    if promo_done is not None:
        rid, said = _finish_promotion(promo_done)
        _retire_outbox(rid, "answered", answered=settled_ans)
        return said
    if settled_id:
        _retire_outbox(settled_id, "answered", answered=settled_ans)
    return _said(act)


def _retire_chat_answer(r: dict[str, Any], dups: list[str], chat: str | None) -> dict[str, Any]:
    _retire_outbox(r["id"], "answered", answered=r["answer"], chat=chat)
    for old_id in dups:
        _retire_outbox(old_id, "superseded", superseded=True, superseded_by=r["id"], chat=chat)
    return r


def heard(message, chat=None):
    """A message from the user arrived in the menubar chat. If it answers a question, write the answer into that
    question's record and return it. Otherwise (plain chat, nothing open) return None."""
    if button_prompt(message):
        return None
    message = reply_of(message)
    if head := ping_reply_head(message):
        via, rec_id, prefix = head
        if phone_origin.here():  # typed into the phone's chat, or one phone_answers.py recorded already
            return None
        delivered_hit: tuple[str, str] | None = None
        settled_ping: dict[str, Any] | None = None
        with book() as recs:
            if hit := _quoted(message, prefix, recs, rec_id=rec_id):
                if _stale_diagnostic(hit[0]):
                    return None
                late = not is_open(hit[0])
                settle(hit[0], hit[1], via)
                if late and (hit[0].get("acts") or hit[0].get("kind") in ("promotion", "demotion")):  # closed before you answered: never carried out
                    hit[0]["did"] = "late"
                settled_ping = hit[0]
            else:
                recorded = _recorded_ping_match(recs, message, prefix, rec_id)
                if recorded is not None:
                    prior, ans_text = recorded
                    if not prior.get("retired") and _retire_outbox(str(prior["id"]), "answered", answered=ans_text):
                        prior["retired"] = True
                    delivered_hit = (str(prior["id"]), ans_text)
                elif rec_id is None:
                    m = REPLY_RE.fullmatch(message)  # asked before this record existed: keep the answer anyway
                    if not m or not m[2].strip():
                        return None
                    r = record(m[1], "ping")
                    settle(r, m[2].strip(), via)
                    recs.append(r)
                    settled_ping = r
        if delivered_hit is not None or settled_ping is None:
            return None  # deliver() recorded it before this turn (retired under lock above)
        _retire_outbox(settled_ping["id"], "answered", answered=settled_ping["answer"])
        return settled_ping
    with book() as recs:
        hit = chat_pick(message, recs, chat)
        if not hit:
            return None
        r, answer = hit
        settle(r, answer, "chat")
        dups = _supersede_chat_duplicates(recs, r)
    return _retire_chat_answer(r, dups, chat)


# Any `[question: …]` line, even a malformed or cut-off one: the app hides them all (StageProtocol.swift staged)
CHAT_MARK_RE = re.compile(r"^[ \t]*`?\[question:([^\]\n]*)(\]`?[ \t]*(?:\n|\Z)|\Z)", re.I | re.M)
_CHAT_ID_RE = re.compile(r"[0-9a-f]+-[0-9a-f]+")


def hide_marks(text):
    """`text` without its `[question: …]` lines outside code, nor a last one cut short, nor a second gap where one stood between
    blank lines, as the app's hideQuestionMarks does. Stage blocks are out already."""
    out: list[str] = []
    fence, hid = "", False
    lines = text.split("\n")
    for i, line in enumerate(lines):
        m = re.match(r"[ \t]*(`{3,}|~{3,})(.*)", line)
        if fence:
            if m and m[1].startswith(fence) and not m[2].strip():
                fence = ""
        elif m and not (m[1][0] == "`" and "`" in m[2]):
            fence = m[1]
        elif (mark := CHAT_MARK_RE.fullmatch(line)) and (mark[2] or i == len(lines) - 1):
            hid = True
            continue
        elif hid and not line.strip() and not (out and out[-1].strip()):
            continue
        hid = False
        out.append(line)
    return "\n".join(out)


_STAGE_OPEN_RE = re.compile(r"(?<!`)```[ \t]*stage[ \t]*(?=$|\{)", re.I)


def _outside_code(text):
    """The text without its fenced code blocks and stage blocks. A stage block may start and end inside a line, as in the app
    (StageProtocol.swift staged): it ends at the first ``` that isn't in a string. A ```stage that starts no block is only words,
    and so is one line that opens and closes its own backticks."""
    out, fence, before, rest = [], "", "", text.split("\n")[::-1]
    while rest:
        line = rest.pop()
        m = re.match(r"[ \t]*(`{3,}|~{3,})(.*)", line)
        if fence == "stage":
            end = next((e.end() for e in re.finditer("```", line) if line.count('"', 0, e.start()) % 2 == 0), None)
            if end is not None:
                fence = ""
                rest.append(before + line[end:])
        elif fence:
            if m and m[1].startswith(fence) and not m[2].strip():
                fence = ""
        elif stage := _STAGE_OPEN_RE.search(line):
            fence, before = "stage", line[:stage.start()]
            rest.append(line[stage.end():])
        elif m and not (m[1][0] == "`" and "`" in m[2]):
            fence = m[1]
        else:
            out.append(line)
    return "\n".join(out)


def _mark_ids(mark, what):
    """The ids after `what` in one mark, say `answered 1a-1, 2b-2 and replaced 3c-3`. None of them if it says anything else, say
    "not answered 1a-1" or "answered 1a-1, replaced"."""
    named: dict[str, set[str]] = {}
    word = ""
    for part in re.split(r"[\s,;:&#]+", mark.lower()):
        if part in ("answered", "replaced") and (not word or named[word]):
            word = part
            named.setdefault(word, set())
        elif word and _CHAT_ID_RE.fullmatch(part):
            named[word].add(part)
        elif part not in ("", "and"):
            return set()
    return named.get(what, set()) if word and named[word] else set()


def _marked(reply, what):
    """The ids a reply's closed marks name as `what`, one or several on a line. One shown in a code block is an example."""
    marks = [m[1] for m in CHAT_MARK_RE.finditer(_outside_code(reply or "")) if m[2]]
    return set().union(*(_mark_ids(mark, what) for mark in marks))


def chat_marked(reply, message, chat=None):
    """Settle the open questions Chief's reply says the user's message answered in their own words (`[question: answered ID]`).
    Returns the last one settled, else None."""
    ids, answer = _marked(reply, "answered"), reply_of(message).partition("\n\nAPPROVED RUN:")[0].strip()
    done = []
    if not ids or not answer or button_prompt(message):
        return None
    with book() as recs:
        for r in open_chat(chat, recs):
            if r["id"] in ids and is_open(r):  # still: an exact copy above may have closed it
                settle(r, answer, "chat")
                done.append((r, _supersede_chat_duplicates(recs, r)))
    for r, dups in done:
        _retire_chat_answer(r, dups, chat)
    return done[-1][0] if done else None


def chat_replaced(reply, new_id, chat=None):
    """Close the open questions Chief's reply says its new one takes the place of (`[question: replaced ID]`). Returns their ids."""
    ids = _marked(reply, "replaced") - {new_id}
    gone: list[str] = []
    if not ids:
        return gone
    with book() as recs:
        for r in open_chat(chat, recs):
            if r["id"] in ids:
                r.update(closed="superseded", closed_ts=int(time.time()), superseded_by=new_id)
                gone.append(r["id"])
    for old_id in gone:
        _retire_outbox(old_id, "superseded", superseded=True, superseded_by=new_id, chat=chat)
    return gone


# the app's own turns (Greenlight.swift checkIn and watchTurn): their questions are the proactive kinds autonomy.py gates
TURNS = {"(Greenlight's idle check-in": "check-in", "(Greenlight's watch": "watch"}


def turn_kind(message):
    """The kind of question a chat turn's reply asks, from the message that started it: an idle check-in, the watch, else None."""
    head = (message or "").lstrip()[:200]
    return next((k for t, k in TURNS.items() if t in head), None)


def said(reply, chat=None, kind=None):
    """Greenlight's reply in the menubar chat: a question when it ends with an Options line (the app puts it in the inbox).
    kind: turn_kind() of the message it answered."""
    visible = re.sub(r"(\s*\[[a-z]+:[^\]\n]*\])+\s*\Z", "", reply or "").strip()
    return asked(visible, via="chat", chat=chat, kind=kind) if split_options(visible)[1] else None


def dismiss(text, key=None, ping=True, chat=None, reason="dismissed", decision_id=None, ordinal=0):
    """The inbox's ✕ on a question: close its open record as dismissed (autonomy.py's gate counts it against its kind).
    reason "cleared": the inbox's Clear all, which the gate doesn't count."""
    question = split_options(text)[0]
    dups: list[str] = []
    with book() as recs:
        matches = [r for r in recs if is_open(r) and r["via"] == ("ping" if ping else "chat")
                   and (r["question"] == question or not ping and r["id"] == decision_id and _quotes(question, r))
                   and ((ping and r["key"] == key) or (not ping and r.get("chat") == chat))]
        target = (next((r for r in matches if r["id"] == decision_id), None) if decision_id is not None
                  else matches[ordinal - 1] if isinstance(ordinal, int) and 0 < ordinal <= len(matches)
                  else matches[-1] if matches and not ordinal else None)
        if target:
            target["closed"] = reason
            target["closed_ts"] = int(time.time())
            if not ping and decision_id is None and not ordinal:
                dups = _supersede_chat_duplicates(recs, target, reason=reason)
    if target:
        _retire_outbox(target["id"], reason, dismissed=True, chat=chat if not ping else None)
        for old_id in dups:
            _retire_outbox(old_id, reason, dismissed=True, chat=chat)
        return target
    return None


T1, T2 = 0.95, 0.65  # autonomy.py's tiers: auto-answer at T1+, preselect at T2+
OUTCOMES = ("advanced", "restuck", "merged", "removed", "reverted", "unknown")
KNOWN_OUTCOMES = frozenset(OUTCOMES) - {"unknown"}
GOOD_OUTCOMES = frozenset({"advanced", "merged"})
OUTCOME_HORIZON = 24 * 3600  # record each carried-out decision's result at +24 h
LAST_SCAN_SLACK = 6 * 3600   # how late past +24 h last.json still stands for the workspace's state then
_NOT_CARRIED_OUT = frozenset({"stale", "failed", "late"})
_MR_IN_REASON_RE = re.compile(r"\bMR\s*([!#]?\d+)")
_APPROVED_RE = re.compile(r"\bapproved\b", re.I)
TICK_ACTS = frozenset({"tell", "fix", "verify", "accept", "fresh", "park"})  # asks.OWN: the answers asks.run_answers carries out on a tick
_MERGED_REASON_RE = re.compile(r"\bmerged\b", re.I)
_REVERT_RE = re.compile(r"\brevert(?:ed|s)\b|^\s*(?:ran\s+)?(?:git\s+)?revert\b", re.I)  # "reverted", "reverts", or a revert run
# the merge commands orchestrate._act_cmd logs (`ran ` + the command's first four words): gh's, glab's, audit.py's checked one
# (unquoted: the python and checkout paths may hold spaces, so the script is found by its own name, audit.py, after a / or space)
_MERGE_CMD_RE = re.compile(r"ran\s+(?:(gh)\s+pr\s+merge|(glab)\s+mr\s+merge|.+?[\s/]audit\.py\s+checked-merge\s+(github|gitlab))(?:\s|$)")
CLOCK_SKEW = 300  # a scan stamped this far past now is still this tick's
_FORGE_SIGIL = {"github": "#", "gitlab": "!"}
_MR_REF_RE = re.compile(r"\s*(?:([\w.-]+(?:/[\w.-]+)+)([!#])|([!#]?))(\d+)\s*")  # 7, #7, !7, owner/repo#7, group/sub/repo!7
_GITHUB_PR_PATH = re.compile(r"/([^/]+/[^/]+)/pull/(\d+)(?:/.*)?")
_GITLAB_MR_PATH = re.compile(r"/(.+?)/-/merge_requests/(\d+)(?:/.*)?")
_PENDING_COPY = "autonomy.outcomes.pending"  # outcomes owed to autonomy.jsonl's auto answers: there until the copy lands


BANDS = ("auto", "suggest", "ask")


def band(p):
    return "auto" if p >= T1 else "suggest" if p >= T2 else "ask"


def _num(x):
    if not isinstance(x, int | float) or isinstance(x, bool):
        return None
    try:
        return float(x) if math.isfinite(x) else None
    except OverflowError:  # an int too large for a float
        return None


def _ts_secs(v):
    n = _num(v)
    if n is not None:
        return n / 1000.0 if n > 1e11 else n
    if isinstance(v, str) and v.strip():
        with contextlib.suppress(ValueError):
            return datetime.datetime.fromisoformat(v.strip().replace("Z", "+00:00")).timestamp()
    return None


def _in_window(ts, start, end):
    val = _ts_secs(ts)
    if val is None or val > end:
        return False
    return val >= start


def _jsonl_records(path):
    if not path.exists():
        return []
    out = []
    with contextlib.suppress(OSError):
        for line in path.read_text(errors="replace").splitlines():
            if line.strip():
                with contextlib.suppress(ValueError):
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
    return out


def _outcomes_of(recs):
    """{record id: (outcome, outcome_at)} of every scored decision."""
    return {r["id"]: (r["outcome"], r.get("outcome_at")) for r in recs if isinstance(r, dict) and isinstance(r.get("id"), str)
            and isinstance(r.get("outcome"), str) and r["outcome"] in OUTCOMES}


def _read_strict(path):
    """Dict records of a JSON-lines journal; a missing file is empty, any other read failure raises (never "empty")."""
    try:
        text = path.read_text(errors="replace")
    except FileNotFoundError:
        return []
    out = []
    for line in text.splitlines():
        with contextlib.suppress(ValueError):
            if isinstance(obj := json.loads(line), dict):
                out.append(obj)
    return out


def _sync_autonomy_outcomes(owe):
    """Copy the scored outcomes onto autonomy.jsonl's auto answers. Under decisions.lock (no decision is published between
    the read and the clear: an older scorer can't clear a marker a newer one set before its write) and then autonomy's lock
    (the order autonomy.act takes them): re-assert the pending marker (owe), read decisions.jsonl afresh and strictly, copy,
    clear. A failed read or copy raises and leaves the marker for the next run."""
    record_fn = _hook("record_autonomy_outcomes", "autonomy", "record_outcomes")
    with _decisions_lock():
        return record_fn(lambda: _outcomes_of(_read_strict(file())), _state() / _PENDING_COPY, owe)


def _carried_out_at(r):
    """Epoch seconds when a decision was carried out (by you or for you), or None when it wasn't (or not yet)."""
    did = r.get("did") if isinstance(r, dict) else None
    if not isinstance(r, dict) or r.get("answer") is None or not isinstance(did, str | type(None)) or did in _NOT_CARRIED_OUT:
        return None
    did_at = _num(r.get("did_at")) if r.get("did") in ("done", "over") else None
    acts, i = r.get("acts"), r.get("picked")
    act = acts[i] if isinstance(acts, list) and isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(acts) else None
    if isinstance(acts, list) and acts and i is not None and act is None:
        return None  # a pick that names none of its actions: whether (and what) ran can't be told
    if act is not None and not (isinstance(act, dict) and isinstance(act.get("id"), str)):
        return None  # a malformed picked action: whether (and when) it ran can't be told
    if did_at is None and act is not None and act["id"] in TICK_ACTS:
        return None  # the tick carries this answer out (asks.run_answers): not until it has ("undone": it never will)
    ans = _num(r.get("answered"))  # any other answer was acted on when given, by whoever asked (settle writes epoch seconds)
    if r.get("did") == "undone" and (ans is None or (_num(r.get("did_at")) or 0) <= ans + OUTCOME_HORIZON):
        return None  # undone inside the window: it may never have run (orchestrate.left_it); undone later, its result stands
    if ans is not None and did_at is not None:
        return max(ans, did_at)
    return did_at if did_at is not None else ans  # no valid time it was carried out: never due (not the question's time)


def _targets(r):
    """The workspaces a decision is about, each with its names hashed once for the diag trail."""
    keys = ("workspace", "worktree_id", "repo", "branch", "step", "mr", "role", "key", "forge", "kind", "sha")
    raw = r.get("workspaces")
    if isinstance(raw, list) and raw:
        ts = [{k: t.get(k) if t.get(k) is not None else r.get(k) for k in keys} for t in raw if isinstance(t, dict)]
    elif r.get("workspace") or r.get("worktree_id"):
        ts = [{k: r.get(k) for k in keys}]
    else:
        return []
    for k in ("workspace", "repo", "branch", "step"):  # the record's own names: one that can't be hashed (a lone surrogate)
        if isinstance(r.get(k), str):                 # leaves the record unscored, as bench and the CLI can't show it either
            diag.h(r[k])
    out = []
    for raw_t in ts:  # a malformed field (a number, a list) makes the target unknowable: it matches nothing, scores unknown
        t: dict[str, Any] = {k: v if isinstance(v, str) else None for k, v in raw_t.items()}
        t["bad"] = any(v is not None and not isinstance(v, str) for v in raw_t.values())
        t["wid_raw"], t["worktree_id"] = t["worktree_id"], (wid := worktree_path(t["worktree_id"]))
        try:
            wt_h = diag.h(os.path.realpath(wid)) if wid else None
        except ValueError:  # a NUL in the path
            t["bad"], wt_h = True, None
        t["mr_id"] = _mr_ident(t["mr"], forge=t["forge"], project=t["repo"])
        try:  # repo_h: the decision's project, from its repo or else its MR ref (acme/widgets#7)
            hashed = {"ws_h": diag.h(t["workspace"]), "repo_h": diag.h(_project(t)), "branch_h": diag.h(t["branch"]),
                      "step_tok": diag.step_token(t["step"])}
        except ValueError:  # a group member's lone surrogate: that target is unknowable, the group's others still count
            hashed, t["bad"] = {"ws_h": None, "repo_h": None, "branch_h": None, "step_tok": (None, None)}, True
        t.update(hashed, wt_h=wt_h)
        t["bad"] = t["bad"] or t["mr_id"] is False  # a ref that names no MR (acme/widgets1) or contradicts its forge or repo
        out.append(t)
    return out


def worktree_path(wid):
    """A worktree id as its path: an Orca id is `repo::path`; cleanup's log and the trail's wt_h have the path alone.
    A native id is the absolute path itself, `::` and all."""
    if not isinstance(wid, str) or not wid:
        return None
    return wid if wid.startswith("/") else wid.split("::", 1)[-1]


def _mr_url(url):
    """{sigil, num, project, host} of a PR or MR web URL, False when it's none: a GitHub PR (owner/repo/pull/N) is only ever
    on github.com, a GitLab MR (group/.../-/merge_requests/N) on any other host (self-managed GitLab, port and all)."""
    if not isinstance(url, str) or len(url) > 2048:
        return False
    try:
        u = urllib.parse.urlsplit(url.strip())
        name, port = (u.hostname or "").lower(), u.port
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not name:
        return False
    rx, sigil = (_GITHUB_PR_PATH, "#") if name == "github.com" else (_GITLAB_MR_PATH, "!")  # by the host's name, not its port
    host = f"[{name}]" if ":" in name else name  # an IPv6 address keeps its brackets, so its port can't run into it
    if port is not None and port != {"https": 443, "http": 80}[u.scheme]:
        host += f":{port}"
    m = rx.fullmatch(u.path)
    return {"sigil": sigil, "num": m[2], "project": m[1], "host": host} if m else False


def _mr_part(ref):
    if not isinstance(ref, str) or len(ref) > 2048:
        return False
    if ref.strip().lower().startswith(("http://", "https://")):
        return _mr_url(ref)
    m = _MR_REF_RE.fullmatch(ref)
    return {"sigil": m[2] or m[3], "num": m[4], "project": m[1]} if m else False


def _mr_ident(ref=None, url=None, iid=None, forge=None, project=None):
    """One MR's identity {sigil, num, project, host} from every form that names it: its ref (7, #7, !7, owner/repo#7 or its
    URL), web URL and iid, checked against its forge and repo. None: nothing names one. False: a form is malformed or they
    disagree (another number, project, host or forge), so it matches nothing. GitLab's !7 and GitHub's #7 differ; a bare 7
    matches either."""
    parts = [_mr_part(ref) if ref not in (None, "") else None, _mr_url(url) if url not in (None, "") else None,
             {"num": str(iid)} if isinstance(iid, int) and not isinstance(iid, bool) or isinstance(iid, str) and iid.isdigit()
             else False if iid not in (None, "") else None]
    if all(x is None for x in parts):
        return None
    out: dict[str, Any] = {"sigil": _FORGE_SIGIL.get(forge) if isinstance(forge, str) and forge else "", "num": None,
                           "project": project.lower() if isinstance(project, str) and "/" in project else None, "host": None}
    for part in parts:
        if part is False:
            return False
        for k, v in (part.items() if isinstance(part, dict) else ()):
            v = v.lower() if isinstance(v, str) and k in ("project", "host") else v
            if v and out[k] and v != out[k]:
                return False
            out[k] = out[k] or v
    return out if out["num"] else False


def _same_repo(a, b, loose=False):
    """Whether evidence about repo b can be about a decision on repo a: either unknown, or equal. loose: also a local
    project (no owner) that may since have been given a forge repo by workbench promote, under any name (never the other
    way round). That's only enough to say the checkout wasn't removed: it could as well be another repo's at the same path."""
    if not (isinstance(a, str) and isinstance(b, str) and a and b) or a.lower() == b.lower():  # forges ignore case
        return True
    return loose and "/" not in a and "/" in b


def _other_forge(a, b, loose=False):
    """Whether forge b differs from the decision's a, both known: "" is a local project's (none), and only loose (promote)
    lets a local one match a forge's evidence."""
    return isinstance(a, str) and isinstance(b, str) and a != b and not (loose and a == "")


def _same_mr(a, b):
    """Whether two _mr_ident identities can be the same MR: either names none, or every part both know agrees."""
    if a is False or b is False:  # a malformed or self-contradicting MR is no evidence about any decision
        return False
    if a is None or b is None:
        return True
    return a["num"] == b["num"] and all(not (a[k] and b[k]) or a[k] == b[k] for k in ("sigil", "project", "host"))


_ANY_MR = object()  # _same_target: leave the MR out of it


def _same_target(t, name=None, wid=None, repo=None, mr=None, branch=None, forge=None, loose=False):
    """Whether evidence about (name, worktree id, repo, MR identity, branch) is about target t. A worktree id on both sides
    decides; else the name in the same repo. A different MR or branch, on both sides, never matches."""
    path = worktree_path(wid)
    if not _same_repo(t["repo"], repo, loose) or _other_forge(t["forge"], forge, loose):
        return False
    mine = _project(t)
    if not loose and mine and isinstance(repo, str) and repo and mine.lower() != repo.lower():
        return False  # the decision's project (its repo, else its MR ref's) and the evidence's disagree
    if t["worktree_id"] and path:  # Orca ids (repo::path) on both sides compare whole; else by path
        both_ids = all(isinstance(x, str) and not x.startswith("/") for x in (wid, t["wid_raw"]))
        if (wid != t["wid_raw"]) if both_ids else (path != t["worktree_id"]):
            return False
    elif not (t["workspace"] and name == t["workspace"]):
        return False
    elif not loose and not (mine and isinstance(repo, str) and repo):
        return False  # a workspace name alone could be another repo's same-named checkout: both must name the project
    return (mr is _ANY_MR or _same_mr(t["mr_id"], mr)) and not (t["branch"] and branch and t["branch"] != branch)


def _match_log(t, e):
    m = _MR_IN_REASON_RE.search(e["reason"]) if isinstance(e.get("reason"), str) else None  # cleanup's "MR !8 merged"
    ref = e.get("mr") or (m and m.group(1))
    forge = {"!": "gitlab", "#": "github"}.get(ref[:1]) if isinstance(ref, str) else None  # cleanup's sigil says which
    forge = e["forge"] if isinstance(e.get("forge"), str) and e["forge"] else forge
    wid = e["id"] if isinstance(e.get("id"), str) and e["id"] else e.get("path")  # orchestrate's merge: the whole repo::path id
    if not _row_ok(e):
        return False  # an entry whose own id and path disagree names no one checkout
    theirs, mine = _log_project(e, ref, forge), _project(t)
    if theirs and mine and theirs.lower() != mine.lower():
        return False  # another project's, whatever path or name it shares (the decision's project: its repo, else its MR's)
    return _same_target(t, e.get("name") or e.get("ws"), wid, theirs, _mr_ident(ref, forge=forge, project=_log_project(e)),
                        e.get("branch"), forge)


def _project(t):
    """The decision's project: its repo, else its MR ref's (acme/widgets#7)."""
    return t["repo"] or (t["mr_id"]["project"] if isinstance(t["mr_id"], dict) else None)


def _named(t, e, forge=None):
    """Whether a log entry names the decision's own checkout (its path) or project, not just a workspace name and a number
    another repo's checkout could share. (_match_log has rejected any conflict between them.)"""
    theirs = _log_project(e, e.get("mr") if isinstance(e.get("mr"), str) else None, forge)
    return (isinstance(e.get("path"), str) and bool(e["path"]) and bool(t["worktree_id"])) or bool(_project(t) and theirs)


def _log_project(e, ref=None, forge=None):
    """The project a log entry names: its repo field (orchestrate's merges), else its qualified ref's (acme/widgets#7)."""
    if isinstance(e.get("repo"), str) and e["repo"]:
        return e["repo"]
    ident = _mr_ident(ref, forge=forge) if ref is not None else None
    return ident["project"] if isinstance(ident, dict) else None


def _match_event(t, e):
    if t["repo_h"] and e.get("repo_h") and e["repo_h"] != t["repo_h"]:
        return False
    if t["branch_h"] and e.get("branch_h") and e["branch_h"] != t["branch_h"]:
        return False  # the same checkout, switched to another branch: its moves aren't this decision's
    if t["wt_h"] and e.get("wt_h"):
        return e["wt_h"] == t["wt_h"]
    return bool(t["ws_h"] and t["repo_h"] and e.get("repo_h")) and e.get("ws_h") == t["ws_h"]  # by name: in the same repo


def _row_mr(r):
    """A scan row's MR identity (its ref, web URL and iid must agree with each other and its forge and project)."""
    mr = r.get("mr")
    if not isinstance(mr, dict) or not mr:
        return None if mr is None or mr == {} else False
    outer, inner = r.get("forge"), mr.get("forge")
    if not all(f is None or isinstance(f, str) and f for f in (outer, inner)) or outer and inner and outer != inner:
        return False  # a malformed forge, or the row's and its MR's disagree
    ident = _mr_ident(mr.get("ref"), mr.get("web_url"), mr.get("iid"), outer or inner, r.get("project"))
    return False if ident is None else ident  # an MR that names no MR (only its state) is anyone's: it matches none


def _find_row(t, rows, check_mr=True, loose=False):
    """The scan row about target t (its MR checked last: parsing it is the costly part)."""
    return next((r for r in rows if isinstance(r, dict) and _row_ok(r) and _same_target(
        t, r.get("name"), r.get("id"), r.get("project"), _ANY_MR, r.get("branch") if check_mr else None, r.get("forge"), loose)
        and (not check_mr or _same_mr(t["mr_id"], _row_mr(r)))), None)


def _path_taken(t, rows):
    """Whether a scan row (any repo or forge) has the decision's checkout path."""
    return bool(t["worktree_id"]) and any(isinstance(r, dict) and _row_path(r) == t["worktree_id"] for r in rows)


def _row_path(r):
    """A scan row's checkout path: from its id (repo::path or the path), else its path field (None when they disagree)."""
    if not _row_ok(r):
        return None
    return worktree_path(r.get("id")) or (r["path"] if isinstance(r.get("path"), str) and r["path"] else None)


def _row_ok(r):
    """A row (or log entry) whose id and path, when both are given, name the same checkout."""
    wid, path = r.get("id"), r.get("path")
    return not (isinstance(wid, str) and wid and isinstance(path, str) and path and worktree_path(wid) != path)


def _switched(t, rows):
    """Whether the scan has the decision's checkout on another branch than the decision's."""
    return bool(t["worktree_id"] and t["branch"]) and any(
        isinstance(r, dict) and _row_path(r) == t["worktree_id"] and isinstance(r.get("branch"), str)
        and r["branch"] and r["branch"] != t["branch"] for r in rows)


def _gone(t, rows):
    """Whether the decision's checkout is really gone, not just missing from the scan (which skips a detached or broken
    one that is still there): its absolute path is confirmed missing, or the scan has another checkout there. A path that
    can't be looked at (permissions) proves nothing."""
    path = t["worktree_id"]
    if not path or not os.path.isabs(path):
        return False
    if any(isinstance(r, dict) and not _row_ok(r) and path in (worktree_path(r.get("id")), r.get("path")) for r in rows):
        return False  # a row at this path whose id and path disagree: what's there can't be told
    if _path_taken(t, rows):
        return True
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError):
        return False
    return False


def _index(items, *keys):
    """{value of any of keys: [items]}, so a target looks only at the evidence that may be about it."""
    out: dict[Any, list[dict[str, Any]]] = {}
    for e in items:
        for k in keys:
            if isinstance(e.get(k), str) and e[k]:
                out.setdefault(e[k], []).append(e)
    return out


def _candidates(index, *values):
    seen: dict[int, dict[str, Any]] = {}
    for v in values:
        for e in index.get(v, ()) if v else ():
            seen[id(e)] = e
    return list(seen.values())


def _ask_index(recs):
    """{(kind, step): [(asked at, target, id)]}: the questions a restuck check looks through."""
    out: dict[tuple, list] = {}
    for r in recs:
        ts = _num(r.get("ts")) if isinstance(r, dict) else None
        if ts is None or not isinstance(r.get("kind"), str) or not r["kind"] or str(r.get("key") or "").startswith("@undo:"):
            continue
        try:
            targets = _targets(r)
        except Exception:  # noqa: BLE001 - a question too malformed to read (a lone surrogate) is no re-ask of anything
            continue
        for t in targets:
            if t["step"] and not t["bad"]:  # a malformed question is no re-ask of anything
                out.setdefault((r["kind"], t["step"]), []).append((ts, t, r.get("id")))
    return out


def _load_outcome_context(recs, min_t0, now):
    """Read the local journals once for one batch of +24 h outcome evaluations."""
    # strictly: an unreadable audit would hide an undo, and a decision undone in its window must not be scored
    autos = [e for e in _read_strict(_state() / "autonomy.jsonl") if e.get("act") in ("auto", "deadline")]
    auto_by_rec = {e["record"]: e for e in autos if not e.get("cancelled") and isinstance(e.get("record"), str)}
    keys = {e["id"]: e.get("key") for e in autos if isinstance(e.get("id"), str)}  # an @undo: re-ask's original key
    last: dict[str, Any] | None = None
    with contextlib.suppress(OSError, ValueError):
        parsed = json.loads((_state() / "last.json").read_text(errors="replace"))
        if isinstance(parsed, dict) and isinstance(parsed.get("rows"), list):  # a scan without rows is no inventory
            last = parsed
    # strictly too: evidence that couldn't be read would be scored as none, for good
    logs = [e for e in _read_strict(_state() / "log.jsonl") if _in_window(e.get("ts"), min_t0, now)]
    base = _state() / "diag" / "events.jsonl"
    ev_files = [base]
    for i in range(1, diag.KEEP + 1):
        rot = Path(f"{base}.{i}")
        try:
            if rot.stat().st_mtime < min_t0:
                continue
        except OSError:
            continue
        ev_files.append(rot)
    events = [e for f in ev_files for e in _read_strict(f)
              if e.get("kind") == "step_move" and _in_window(e.get("ts"), min_t0, now)]
    return {"autonomy_by_rec": auto_by_rec, "autonomy_keys": keys, "last_ts": _ts_secs(last.get("ts")) if last else None,
            "last_rows": last["rows"] if last else None, "logs": _index(logs, "name", "ws", "path"),
            "events": _index(events, "ws_h", "wt_h"), "asks": _ask_index(recs)}


def _is_revert_entry(e):
    if e.get("reverted") is True:
        return True
    if e.get("ok") is False:
        return False
    # a merge command's line names paths (/opt/revert-123/scripts/audit.py, spaces and all): it says the merge ran, no more;
    # elsewhere a word in a path or ref (cleanup's "branch merged into origin/revert-123") says nothing either
    did = e["did"] if isinstance(e.get("did"), str) else ""
    m = _MERGE_CMD_RE.match(did)
    texts = [did[m.end():] if m else did, e.get("reason")]  # the command itself (paths and all) is argv: what follows it counts
    return any(isinstance(v, str) and _REVERT_RE.search(" ".join(w for w in v.split() if "/" not in w))
               and "not reverted" not in v.lower() for v in texts)


def _cleanup_merged(e):
    """A removal cleanup made because the work merged ("MR !8 merged", "no MR/PR, branch merged into ...")."""
    return e.get("removed") is True and bool(_MERGED_REASON_RE.search(str(e.get("reason") or "")))


def _dict(x):
    return x if isinstance(x, dict) else {}


def _merge_log(t, e):
    """A successful merge command orchestrate logged, by a forge the decision's can be (glab's merge isn't a GitHub PR's)."""
    m = _MERGE_CMD_RE.match(e["did"]) if e.get("ok") is True and isinstance(e.get("did"), str) else None
    if m is None:
        return False
    forge = {"gh": "github", "glab": "gitlab"}.get(m[1] or m[2] or "", m[3])
    sigil = t["mr_id"]["sigil"] if isinstance(t["mr_id"], dict) else ""  # a decision with no forge field: its MR's sigil says
    # which checkout or project merged: a bare "fix" + "#7" could be another repo's #7 under the same name, and a merge
    # naming no MR could be any of the checkout's (an entry without them credits nothing)
    if t["mr_id"] and not isinstance(_mr_ident(e.get("mr")) if e.get("mr") else None, dict):
        return False
    arg = e["did"][m.end():].split()[:1] if m[1] or m[2] else []  # gh pr merge 8: the number it merged
    logged = _mr_ident(e.get("mr")) if e.get("mr") else None
    if arg and arg[0].lstrip("#!").isdigit() and isinstance(logged, dict) and arg[0].lstrip("#!") != logged["num"]:
        return False  # the entry's command and its MR disagree
    return _named(t, e, forge) and not _other_forge(t["forge"], forge) and not (sigil and sigil != _FORGE_SIGIL[forge])


def _done_counts(t, row):
    """Reaching `done` moved the work on when there was no MR to have been closed instead, or this scan shows a review of
    yours still open (approved: greenlight sends a closed one to done too). An authored MR that merged is `merged`.
    Never for cleanup's own question: it asks about work already done or approved."""
    mr = _dict((row or {}).get("mr"))
    if t["cleanup"]:
        return False
    return (not t["mr"] and not mr) or ("review" in (t["role"], mr.get("role")) and str(mr.get("state") or "").lower() in ("opened", "open"))


def _moved_on(t, e, row):
    """A step_move out of the decision's own step (a custom one by its hash: the trail names both ends "custom") to any but error."""
    tok, h = t["step_tok"]
    to = e.get("to")
    return e.get("kind") == "step_move" and e.get("step") == tok and e.get("step_h") == h \
        and isinstance(to, str) and bool(to) and to != "error" and not (to == tok and tok != "custom") \
        and (to != "done" or _done_counts(t, row))


def _classify(rec_id, t, t0, until, ev, row, rows):
    """One target's outcome from the evidence inside [t0, until]: ev = (log entries, step moves, later questions of the
    same kind on the same step) about it; rows = this scan's rows when it stands for +24 h, else None."""
    logs, events, asks = ev
    if rows is not None and _switched(t, rows):  # the checkout is on another branch now: only moves hashed to this one count
        events = [e for e in events if t["branch_h"] and e.get("branch_h") == t["branch_h"]]
    mr = _dict((row or {}).get("mr"))
    if mr.get("state") == "reverted" or any(_is_revert_entry(e) for e in logs) or any(e.get("to") == "reverted" for e in events):
        return "reverted"
    # the scan credits a merge only by the forge's own time, inside the window, of an MR it names (a row's bare
    # {"state": "merged"} could be anyone's): an untimed snapshot taken later can't say the merge came in time
    merged_at = _ts_secs(mr.get("merged_at")) if mr.get("state") == "merged" else None
    timed = merged_at is not None and t0 <= merged_at <= until and isinstance(_row_mr(row), dict)
    # the scan names this MR as merged outside the window: a command or cleanup entry can't say it merged inside it
    contradicted = merged_at is not None and not timed and isinstance(_row_mr(row), dict)
    if t["step"] != "done" and not contradicted and (
            timed or any(_cleanup_merged(e) and _named(t, e) and _in_window(e.get("merged_at"), t0, until) for e in logs)
            or any(_merge_log(t, e) for e in logs)):
        return "merged"
    for ots, ot, oid in asks:  # asked over another PR head, it's about what came after this answer, not the answer
        if oid != rec_id and t0 < ots <= until and not (t["sha"] and ot["sha"] and t["sha"] != ot["sha"]) \
                and _same_target(t, ot["workspace"], ot["wid_raw"], ot["repo"], ot["mr_id"], ot["branch"], ot["forge"]):
            return "restuck"
    if t["mr"] and t["step"] == "review" and not t["cleanup"] and any(e.get("removed") is True and _APPROVED_RE.search(str(e.get("reason") or ""))
                                              for e in logs):
        return "advanced"  # cleanup took a review you approved ("MR !7 approved by me")
    # cleanup took it because its MR merged, at a time it didn't log or outside the window: not this decision's doing,
    # and no removal it caused either
    if any(e.get("removed") is True and not _cleanup_merged(e) for e in logs):
        return "removed"
    # merged after +24 h (or at a time the scan doesn't give): the scan's step is where the merge took it, not where the
    # decision did; and only a step's name counts
    cur = None if mr.get("state") == "merged" and (merged_at is None or merged_at > until or not isinstance(_row_mr(row), dict)) \
        else _dict(_dict(row).get("next")).get("step")
    cur = cur if isinstance(cur, str) else None
    # step moves carry the path's hash, not its repo or forge: once the scan has another checkout there, or this one on
    # another branch, a move without the branch's hash is ambiguous
    replaced = rows is not None and _find_row(t, rows, check_mr=False) is None and _path_taken(t, rows)
    if t["step"] and (cur and cur not in ("error", t["step"]) and (cur != "done" or _done_counts(t, row))
                      or (not replaced and any(_moved_on(t, e, row) for e in events))):
        return "advanced"  # a move inside the window outweighs the checkout missing from a scan taken after it
    if any(_cleanup_merged(e) for e in logs):
        return "unknown"  # cleanup took it for a merge this decision can't claim: its checkout being gone is no removal either
    if rows is not None and _find_row(t, rows, check_mr=False, loose=True) is None and _gone(t, rows):
        return "removed"
    return "unknown"


def _eval_target(rec, t, t0, now, ctx):
    # what happened inside the +24 h window; last.json (this tick's scan) stands for +24 h only while now is close to it,
    # so a backlog scored days late goes on the journals alone
    until, scan_ts = min(now, t0 + OUTCOME_HORIZON), ctx["last_ts"]
    rows = ctx["last_rows"] if (ctx["last_rows"] is not None and scan_ts is not None and now - until <= LAST_SCAN_SLACK
                                and until - LAST_SCAN_SLACK <= scan_ts <= now + CLOCK_SKEW) else None
    if t["bad"]:
        return "unknown"
    row = _find_row(t, rows) if rows is not None else None
    if row is not None and row.get("_stale_forge"):
        row = None  # its forge facts (MR state, step) are a failed listing's leftovers: it says the checkout is there, no more
    # (a cleanup removal for a merge counts by when it merged, so one logged after +24 h is looked at too)
    logs = [e for e in _candidates(ctx["logs"], t["workspace"], t["worktree_id"])
            if (_in_window(e.get("ts"), t0, until) or _cleanup_merged(e) and _in_window(e.get("ts"), t0, now)) and _match_log(t, e)]
    events = [e for e in _candidates(ctx["events"], t["ws_h"], t["wt_h"])
              if _in_window(e.get("ts"), t0 + 1, until) and _match_event(t, e)]  # t0 is whole seconds: the act's second is ambiguous
    asks = ctx["asks"].get((rec.get("kind") if isinstance(rec.get("kind"), str) else None, t["step"]), [])
    return _classify(rec.get("id"), t, t0, until, (logs, events, asks), row, rows)


def _cleanup_question(t, ctx):
    """Whether cleanup asked it (key @cleanup); undo's re-ask (@undo:<auto id>) by the key of the auto answer it undid,
    else (that entry gone) by its kind."""
    key = str(t["key"] or "")
    if not key.startswith("@undo:"):
        return key == "@cleanup"
    aid = key[len("@undo:"):]
    return ctx["autonomy_keys"][aid] == "@cleanup" if aid in ctx["autonomy_keys"] else t["kind"] == "cleanup"


def evaluate_outcome(rec, ctx, now):
    """One carried-out decision's +24 h result: advanced, restuck, merged, removed, reverted or unknown (None: not carried out)."""
    t0 = _carried_out_at(rec)
    if t0 is None:
        return None
    undone = _num((ctx["autonomy_by_rec"].get(rec.get("id")) or {}).get("undone"))
    if undone is not None and undone <= t0 + OUTCOME_HORIZON:
        return None  # you took it back inside the window: whether it ran (orchestrate.left_it) isn't known, so no outcome
    outs = [_eval_target(rec, t | {"cleanup": _cleanup_question(t, ctx)}, t0, now, ctx) for t in _targets(rec)]
    if "reverted" in outs:
        return "reverted"
    if "restuck" in outs:
        return "restuck"
    known = [o for o in outs if o != "unknown"]
    if not known:
        return "unknown"
    if all(o == "merged" for o in known):
        return "merged"
    if any(o in GOOD_OUTCOMES for o in known):
        return "advanced"
    return "removed"


def migrate_kinds():
    """Rewrite any non-canonical kind spellings (e.g. ci_green -> ci-green) in decisions.jsonl once under lock."""
    changed = 0
    with book() as recs:
        for r in recs:
            if isinstance(r, dict) and isinstance(r.get("kind"), str) and r["kind"]:
                canon = _canon_kind(r["kind"])
                if canon != r["kind"]:
                    r["kind"] = canon
                    changed += 1
    return changed


def record_outcomes(now=None):
    """Record the +24 h outcome of every carried-out decision that's due, on decisions.jsonl and on autonomy.jsonl's auto
    answers. Scored from a snapshot outside the lock; written under it, once. Returns what it recorded."""
    now_ts = time.time() if now is None else float(now)
    if any(isinstance(r, dict) and isinstance(r.get("kind"), str) and r["kind"] and _canon_kind(r["kind"]) != r["kind"]
           for r in load()):
        migrate_kinds()
    snapshot = [r for r in load() if isinstance(r, dict) and r]
    ids = collections.Counter(r.get("id") for r in snapshot if isinstance(r.get("id"), str))
    due = [(r, t0) for r in snapshot if isinstance(r.get("id"), str) and r["id"] and ids[r["id"]] == 1  # a shared id: whose is it?
           and r.get("outcome") is None and r.get("outcome_at") is None and (t0 := _carried_out_at(r)) is not None
           and now_ts >= t0 + OUTCOME_HORIZON + 1]  # answered is whole seconds
    scored = {}
    if due:
        ctx = _load_outcome_context(snapshot, min(t0 for _, t0 in due), now_ts)
        for r, _ in due:  # None: undone in the window, settled with no outcome
            try:
                scored[r["id"]] = evaluate_outcome(r, ctx, now_ts)
            except Exception as e:  # noqa: BLE001 - one malformed record stays unscored; the rest still land
                diag.event("outcome_skip", **diag.failure(e))
    recorded: list[dict[str, Any]] = []
    if scored:
        with book() as recs:
            if [r for r in recs if isinstance(r, dict) and r] != snapshot:  # a record changed (answered, carried out, asked again)
                return []  # since the snapshot: the next tick scores it from what's there then
            if any(v is not None for v in scored.values()):
                (_state() / _PENDING_COPY).touch()  # before the write (else no write): the copy is owed even if we die right after
            for r in recs:
                if isinstance(r, dict) and r.get("outcome") is None and r.get("outcome_at") is None and isinstance(r.get("id"), str) and r["id"] in scored:
                    r["outcome_at"] = int(now_ts)
                    if scored[r["id"]] is None:
                        continue
                    r["outcome"] = scored[r["id"]]
                    recorded.append({"id": r["id"], "kind": r.get("kind") if isinstance(r.get("kind"), str) else None,
                                     "workspace": r.get("workspace") if isinstance(r.get("workspace"), str) else None,
                                     "outcome": r["outcome"], "outcome_at": r["outcome_at"]})
    # the copy is owed until it lands: a failed one (a full disk) is repaired on the next run, even with nothing new scored
    if recorded or (_state() / _PENDING_COPY).exists():
        _sync_autonomy_outcomes(bool(recorded))
    return recorded


def _cal_bucket():
    return {"n": 0, "right": 0}


def _out_bucket():
    return {"outcome_n": 0, "outcome_good": 0}


def calibrate(recs=None, *, verdicts=None):
    """Empirical agreement and outcome rates of decisions per kind and P band:
    {kind: {n, right, acc, outcome_n, outcome_good, outcome_rate, bands: {auto|suggest|ask: {n, right, acc}},
    outcome_bands: {auto|suggest|ask: {outcome_n, outcome_good, outcome_rate}}}}.
    Right: you picked the proposed option. Outcome rate: (advanced + merged) / known outcomes.
    verdicts: optional wider record list for resolving undo re-ask records when `recs` is a filtered subset."""
    recs = load() if recs is None else recs
    reasked = {e["record"]: e.get("reasked_record") for e in _read_strict(_state() / "autonomy.jsonl")  # unreadable: raises
               if e.get("undone") and isinstance(e.get("record"), str) and isinstance(e.get("reasked_record"), str | type(None))}
    recs = [r for r in recs if isinstance(r, dict)]
    lookup = recs if verdicts is None else [r for r in verdicts if isinstance(r, dict)]
    by_id = {r["id"]: r for r in lookup if isinstance(r.get("id"), str) and r["id"]}
    out: dict[str, dict[str, Any]] = {}
    for r in recs:
        if r.get("answer") is None or not isinstance(r.get("kind"), str) or not r["kind"]:
            continue
        prop = r.get("proposal") if isinstance(r.get("proposal"), dict) else None
        rid = r.get("id") if isinstance(r.get("id"), str) else None
        verdict = (by_id.get(reasked.get(rid)) if r.get("answer_via") in ("auto", "deadline") else r) if prop else None
        # an agreement sample needs the proposed index; the answer's choice None (typed, no option) is a disagreement
        has_agree = bool(prop and verdict is not None and verdict.get("answer") is not None
                         and isinstance(prop.get("index"), int) and not isinstance(prop["index"], bool))
        out_val = r.get("outcome")
        has_outcome = isinstance(out_val, str) and out_val in KNOWN_OUTCOMES
        if not has_agree and not has_outcome:
            continue
        k = out.setdefault(r["kind"], {**_cal_bucket(), **_out_bucket(), "bands": {b: _cal_bucket() for b in BANDS},
                                       "outcome_bands": {b: _out_bucket() for b in BANDS}})
        bname = (band(prop["prob"]) if prop and _num(prop.get("prob")) is not None
                 else "auto" if r.get("answer_via") == "auto" else None)
        if has_agree and bname is not None and verdict is not None and prop:
            right = int(verdict.get("choice") == prop["index"])
            for s in (k, k["bands"][bname]):
                s["n"] += 1
                s["right"] += right
        if has_outcome:
            good = int(out_val in GOOD_OUTCOMES)
            for s in ([k, k["outcome_bands"][bname]] if bname is not None else [k]):
                s["outcome_n"] += 1
                s["outcome_good"] += good
    for k in out.values():
        for s in [k, *k["bands"].values()]:
            s["acc"] = round(s["right"] / s["n"], 3) if s["n"] else None
        for s in [k, *k["outcome_bands"].values()]:
            s["outcome_rate"] = round(s["outcome_good"] / s["outcome_n"], 3) if s["outcome_n"] else None
    return out


def format_calibrate(cal):
    """Human-readable calibration lines showing both agreement rate and outcome rate per kind and band."""
    lines = []
    for k, v in sorted(cal.items()):
        agree = f"{v['right']}/{v['n']} right ({v['acc']:.0%})" if v.get("n") else "0/0 right (-)"
        out_s = f"  {v['outcome_good']}/{v['outcome_n']} ok ({v['outcome_rate']:.0%})" if v.get("outcome_n") else ""
        parts = []
        for b in BANDS:
            x = {**(v.get("bands") or {}).get(b, {}), **(v.get("outcome_bands") or {}).get(b, {})}
            if x.get("n") and x.get("outcome_n"):
                parts.append(f"{b} {x['right']}/{x['n']} ({x['outcome_good']}/{x['outcome_n']} ok)")
            elif x.get("n"):
                parts.append(f"{b} {x['right']}/{x['n']}")
            elif x.get("outcome_n"):
                parts.append(f"{b} {x['outcome_good']}/{x['outcome_n']} ok")
        lines.append(f"{k:18} {agree}{out_s}   {'  '.join(parts)}".rstrip())
    return lines


def resolve(key, why, withdraw=None):
    """Close a shared question under the answer lock. A failed withdrawal leaves its keys open for retry."""
    keys = {key}
    with book() as recs:
        for r in recs:
            if "key" in r and "answer" in r and "closed" in r and is_open(r) and _owns_key(r, key):
                r["closed"] = f"resolved: {why}"
                r["closed_ts"] = int(time.time())
                keys.update(r.get("loop_keys", ()))
                if r["key"]:
                    keys.add(r["key"])
        if withdraw:
            for delivered in keys:
                withdraw(delivered)
    return keys


def forget_chat(chat=None, *, reason="chat cleared", ids=None):
    """Close open chat questions (on `chat.py new` or when a pending question goes stale); ids: only these."""
    closed_ids: list[str] = []
    with book() as recs:
        for r in open_chat(chat, recs):
            if ids is None or r["id"] in ids:
                r["closed"] = f"resolved: {reason}"
                closed_ids.append(r["id"])
    for rid in closed_ids:
        _retire_outbox(rid, reason, chat=chat)


def quiet(fn, *args, **kw):
    """Call one of the writers above without ever failing the caller: the ping still goes out, the chat turn still runs."""
    try:
        return globals()[fn](*args, **kw)
    except Exception as e:
        print(f"decision record: {e}", file=sys.stderr)


def workspace_answers(name, replies):
    """Record a successful answer sheet submission through the shared decision journal."""
    records = []
    for question, options, answer in replies:
        r = record(question, "ask", ws=[name], infer_ws=False)
        r["workspace"] = name
        r["options"] = options
        settle(r, answer, "ask")
        records.append(r)
    _append_records(records)


def hook(payload):
    """Claude Code's PostToolUse payload for AskUserQuestion: one complete record per question.
    The answers come as {question text: answer} in tool_response (what Claude Code's transcripts hold), else in
    tool_input; the plain-text form (`"question"="answer"`) is read too."""
    if payload.get("tool_name") != "AskUserQuestion":
        return []
    inp, res = payload.get("tool_input") or {}, payload.get("tool_response")
    answers = (res.get("answers") if isinstance(res, dict) else None) or inp.get("answers") or {}
    flat = res if isinstance(res, str) else ""
    out = []
    for i, q in enumerate(inp.get("questions") or []):
        labels = [o.get("label", "") for o in q.get("options") or []]
        ans = answers.get(q["question"])
        if ans is None and (m := re.search(re.escape(f'"{q["question"]}"="') + r'(.*?)"(?=[,.]|\s*$)', flat, re.S)):
            ans = m[1]
        # a multi-select names its workspaces in the options ("which of these runs can I delete?")
        r = record(q["question"], "ask", kind=q.get("header"), also="\n".join(labels))
        r["id"] += f"-{i}"
        r["options"] = labels
        if ans is not None:
            ans = ans if isinstance(ans, str) else ", ".join(map(str, ans))
            settle(r, ans, "ask")
            if q.get("multiSelect"):  # every option the answer holds
                r["choice"] = [n for n, l in enumerate(labels) if l and l.lower() in ans.lower()]
        out.append(r)
    if out:
        _append_records(out)
    return out


def _write_pinged_dict(p, cur):
    tmp = p.with_suffix(f".{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cur, fh)
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _restore_pinged_key(key, ts, *, only_if_missing=False):
    """Re-add `key` to `pinged.json` atomically while the caller holds `ping.lock`.

    Returns the previous value for `key`, or `None` if `key` was absent.
    """
    p = _state() / "pinged.json"
    try:
        cur = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(cur, dict):
            cur = {}
    except (FileNotFoundError, ValueError):
        cur = {}
    if only_if_missing and key in cur:
        return cur[key]
    prev_val = cur.get(key)
    cur[key] = ts
    _write_pinged_dict(p, cur)
    return prev_val


def _rollback_pinged_key(key, prev_val):
    """Best-effort revert of `_restore_pinged_key` if `book()` fails to commit `decisions.jsonl`."""
    p = _state() / "pinged.json"
    try:
        cur = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(cur, dict):
            return
        if prev_val is None:
            cur.pop(key, None)
        else:
            cur[key] = prev_val
        _write_pinged_dict(p, cur)
    except (OSError, ValueError):
        pass


def reopen_record(record_id=None, *, key=None, text=None):
    """Re-open an auto-resolved ping record when the user clicks Reopen in the Inbox.

    Clears `closed`/`closed_ts`/`valid_while`, sets `user_reopened=True` so subsequent scans do not
    immediately re-clear it, and restores `pinged.json` when keyed. Lock order matches `greenlight.resolve`
    (`ping.lock` -> `book()`).
    """
    rid_s = str(record_id or "").strip()
    key_s = str(key or "").strip()
    raw_text = str(text or "").strip()
    text_s = split_options(raw_text)[0].strip() if raw_text else ""
    if not (rid_s or key_s or text_s):
        return {"ok": False, "why": "missing identifier"}
    state = _state()
    state.mkdir(parents=True, exist_ok=True)
    with (state / "ping.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now_ts = int(time.time())
        pinged_rollback = None
        try:
            with book() as recs:
                matches = [
                    r for r in recs if r.get("via") == "ping" and (
                        (rid_s and r.get("id") == rid_s)
                        or (not rid_s and key_s and r.get("key") == key_s
                            and (not text_s or r.get("question") == text_s))
                        or (not rid_s and not key_s and text_s and r.get("question") == text_s)
                    )
                ]
                target = matches[-1] if matches else None
                if target is None:
                    return {"ok": False, "why": "not found or already answered"}
                if is_open(target):
                    if target.get("key"):
                        _restore_pinged_key(str(target["key"]), now_ts, only_if_missing=True)
                    return {"ok": True, "id": target["id"], "key": target.get("key"), "already_open": True}
                if target.get("answer") is not None or not str(target.get("closed") or "").startswith("resolved:"):
                    return {"ok": False, "why": "not found or already answered"}
                tkey = target.get("key")
                if tkey and any(
                    o is not target and "key" in o and "answer" in o and "closed" in o
                    and is_open(o) and _owns_key(o, tkey)
                    for o in recs
                ):
                    return {"ok": False, "why": "a newer question for this key is already open"}
                if tkey:
                    pinged_rollback = (str(tkey), _restore_pinged_key(str(tkey), now_ts))
                target["closed"] = None
                target.pop("closed_ts", None)
                target.pop("valid_while", None)
                _restart_ping(target)
                target["user_reopened"] = True
                target["last_ts"] = now_ts
                return {"ok": True, "id": target["id"], "key": tkey}
        except BaseException:
            if pinged_rollback is not None:
                _rollback_pinged_key(*pinged_rollback)
            raise


def main():
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print((__doc__ or "").strip())
        return
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "hook":
        try:  # a hook must never get in the session's way: silent, exit 0, whatever arrives
            hook(json.loads(sys.stdin.read() or "{}"))
        except Exception:
            pass
        return
    if cmd == "dismiss":
        try:  # the app's ✕: never in the way
            d = json.loads(sys.stdin.read() or "{}")
            for q in d if isinstance(d, list) else [d]:  # a list: Clear all
                dismiss(q["text"], q.get("key"), q.get("ping", True), q.get("chat") or None,
                        "cleared" if q.get("reason") == "cleared" else "dismissed", q.get("decision_id"), q.get("ordinal", 0))
        except Exception as e:
            print(f"decision record: {e}", file=sys.stderr)
        return
    if cmd == "reopen":  # the app's Inbox Reopen button on an auto-cleared ping
        try:
            d = json.loads(sys.stdin.read() or "{}")
            if not isinstance(d, dict):
                d = {}
            print(json.dumps(reopen_record(d.get("record") or d.get("decision_id"), key=d.get("key"), text=d.get("text"))))
        except Exception as e:  # noqa: BLE001 - return structured error to the app
            print(json.dumps({"ok": False, "why": f"{type(e).__name__}: {e}"[:300]}))
        return
    if cmd == "answer":  # the app's answer to a ping (Core.deliver): what became of it, as JSON
        try:
            print(json.dumps(deliver(sys.stdin.read())))
        except Exception as e:  # noqa: BLE001 - the app shows the reason and offers Retry
            print(json.dumps({"did": "error", "why": f"{type(e).__name__}: {e}"[:300]}))
        return
    if cmd == "calibrate":
        cal = calibrate()
        if "--json" in sys.argv:
            return print(json.dumps(cal, indent=1))
        for line in format_calibrate(cal):
            print(line)
        return
    if cmd == "outcomes":
        rec_out = record_outcomes()
        if "--json" in sys.argv:
            return print(json.dumps(rec_out, indent=1))
        for o in rec_out:
            print(f"{o['id']}  {o['kind'] or '-':18} {o['workspace'] or '-':24} {o['outcome']}")
        return
    recs = [r for r in load() if "--open" not in sys.argv or is_open(r)]
    if "--json" in sys.argv:
        print(json.dumps(recs, indent=1))
        return
    for r in recs:
        about = r["workspace"] or (f"{len(r['workspaces'])} workspaces" if r.get("workspaces") else "-")
        end = r["answer"] if r["answer"] is not None else f"({r['closed'] or 'open'})"
        print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['ts']))}  {r['via']:4} {r['kind'][:18]:18} {about[:28]:28} "
              f"{' '.join(r['question'].split())[:70]} → {end[:60]}")


if __name__ == "__main__":
    if not any(a in ("-h", "--help") for a in sys.argv[1:]):
        diag.check_state(0 if sys.argv[1:2] == ["hook"] else diag.MISFIT)  # a hook stays silent
    main()
