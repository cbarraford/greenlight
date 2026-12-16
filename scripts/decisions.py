#!/usr/bin/env python3
"""The decision record: every question greenlight puts to the user, the situation it was asked in, and the answer.

One JSON object per line in ~/.greenlight/decisions.jsonl. The answer is written into the question's own record:

    {"id", "ts", "via": "ping" | "chat" | "ask", "key", "kind", "question", "options": [...],
     "workspace", "repo", "role", "step", "owner", "mr", "mr_host",  # the workspace it's about, as of the last scan
     "workspaces": [{...}, ...],                           # only when it's about several: the fields above then hold what they share
     "answer", "answered", "answered_ns", "answer_via", "choice",  # choice: the option picked (its index), None if typed
     "closed",                                             # ended with no answer: "superseded", "dismissed" (the inbox's ✕) or "resolved: <why>"
     "proposal"}                                           # autonomy.py's guess before it was asked: {choice, index, prob, tier, provider}; pings of a known kind only

Who writes it: `greenlight.py ping` / `resolve` (pings), chat.py (the menubar chat's own questions, and every answer
that comes back through it: an inbox chip, a banner reply, a typed message), and `decisions.py hook`, SKILL.md's
PostToolUse hook on AskUserQuestion (question and answer at once).

    decisions.py list [--open] [--json]    # the record, oldest first
    decisions.py calibrate [--json]        # per kind: how often autonomy.py's proposals matched your answer, by P band
    decisions.py dismiss < {"text", "key", "ping"}   # the app's ✕ on an inbox question
    decisions.py hook < hook JSON          # Claude Code's PostToolUse payload for one AskUserQuestion call

Stdlib only, and it never imports greenlight.py (whose import reads config and may call the forge).
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

STATE = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
FIELDS = ("workspace", "worktree_id", "repo", "forge", "branch", "role", "step", "owner", "mr", "mr_host", "_stale_forge", "goal", "sha", "target_branch")
# what the app sends for an answer to a ping: Greenlight.swift answer() and reply(to:)
REPLY = {"inbox": '(Replying to your question: "', "notification": '(Replying to your notification: "'}
REPLY_RE = re.compile(r'\(Replying to your (?:question|notification): "(.*)"\)\n(.*)', re.S)


def file():
    return STATE / "decisions.jsonl"


_LOAD_LOCK = threading.Lock()
_LOAD_CACHE: tuple[tuple[str, int, int, int, int] | None, list[dict]] = (None, [])


def clear_cache():
    """Reset the in-process stat-keyed decisions.jsonl cache."""
    global _LOAD_CACHE
    with _LOAD_LOCK:
        _LOAD_CACHE = (None, [])


def _load_uncached(f):
    if not f.exists():
        return []
    records = []
    for line in f.read_text().splitlines():
        if line.strip():
            with contextlib.suppress(ValueError):  # an interrupted append must not hide earlier valid answers
                records.append(json.loads(line))
    return records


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
def book():
    """Every record, under a lock. What the caller leaves in the list is written back."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(STATE, 0o700)
    with open(STATE / "decisions.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # a scan's ping and a chat answer can land together
        recs = _load_uncached(file())
        yield recs
        tmp = file().with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in recs))
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, file())
        clear_cache()


def split_options(text):
    """("question", ["a", "b"]) from text ending in a line `Options: a | b`, as the app's splitOptions does."""
    lines = text.strip().split("\n")
    last = lines[-1].strip().strip("`")
    if not last.lower().startswith("options:"):
        return text.strip(), []
    return "\n".join(lines[:-1]).strip(), [o.strip() for o in last[8:].split("|") if o.strip()]


def rows():
    f = STATE / "last.json"
    try:
        return json.loads(f.read_text()).get("rows", []) if f.exists() else []
    except ValueError:
        return []


def situation(r):
    """A scan row as the situation a question was asked in."""
    mr, nxt = r.get("mr") or {}, r.get("next") or {}
    try:
        host = urllib.parse.urlsplit(str(mr.get("web_url") or "").strip()).hostname or ""
    except ValueError:
        host = ""
    return {"_stale_forge": bool(r.get("_stale_forge")), "mr_host": host,
            "workspace": r["name"], "worktree_id": r["id"], "repo": r.get("project"), "role": mr.get("role"), "step": nxt.get("step"),
            "owner": nxt.get("owner"), "mr": mr.get("ref"), "goal": r.get("goal"), "sha": mr.get("sha"),
            "target_branch": mr.get("target_branch"), "forge": r.get("forge"), "branch": r.get("branch")}


def situations(names=(), text="", infer_ws=True):
    """The scanned workspaces a question is about: the ones named (name or id), else the ones its text names."""
    scanned = rows()
    by = {r["id"]: r for r in scanned} | {r["name"]: r for r in scanned}
    hit = [by[n] for n in names if n in by]
    if not hit and infer_ws and text:
        # ponytail: a name counts when it stands alone in the text; a 3-letter workspace called "fix" would over-match
        hit = [r for r in scanned if len(r["name"]) > 3 and re.search(rf"(?<![\w/.-]){re.escape(r['name'])}(?![\w/-])", text)]
    return [situation(r) for r in {r["id"]: r for r in hit}.values()]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


def kind_of(kind, key, sits):
    """The sort of question, so the same question asked twice can be told apart from a new one. Given, else guessed."""
    if kind:
        return slug(kind)
    if key and key.startswith("@"):  # @no-repo:acme/x, @held-merges, @ci-health-runs-20261025
        return re.sub(r"(-[\d.]+[a-z]?)+$", "", slug(re.split(r"[:!]", key[1:])[0])) or "other"
    steps = {s["step"] for s in sits if s.get("step")}
    return steps.pop() if len(steps) == 1 else "other"


def choice(options, answer):
    low = [o.lower() for o in options]
    a = " ".join(answer.lower().split())
    return low.index(a) if a in low else None


def norm_options(options):
    """Normalised option labels for situation fingerprinting: lowercased, collapsed whitespace."""
    return tuple(" ".join(str(o).lower().split()) for o in (options or ()) if str(o).strip())


def situation_fingerprint(rec, ws=()):
    """Stable hash of a ping's situation: kind, worktree id(s), lifecycle step, and normalised options.
    Leaves out commit sha, card generation, and ephemeral ping keys."""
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
    opts = norm_options(rec.get("options"))
    raw = json.dumps([kind, target, step, opts], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _matching_pings(recs, fp):
    return [r for r in recs if r.get("via") == "ping" and (r.get("situation") or situation_fingerprint(r)) == fp]


def _user_answered_streak(matching):
    """Consecutive user-answered records ending at the newest match (0 if the latest was unanswered or auto)."""
    n = 0
    for r in reversed(matching):
        if r.get("answer") is not None and r.get("answer_via") != "auto":
            n += 1
        else:
            break
    return n


def _dedupable(r, cut):
    """True when an existing ping record should absorb a repeat instead of creating a new record/banner."""
    return (bool(r) and r.get("answer") is None and r.get("closed") != "superseded"
            and (is_open(r) or (r.get("closed_ts") or r.get("ts") or 0) > cut))


def match_ping(text, key=None, ws=(), kind=None, window=24 * 3600, now=None):
    """Match a ping against prior records by situation fingerprint.

    If the newest matching record is open or closed within `window` seconds without a user answer (and not
    superseded), update it in place (`asked` count, `last_ts`) and return {"deduped": True, ...}. A record
    auto-closed by `resolve` (not dismissed/cleared by the user) is re-opened in place so it stays answerable
    without sending a new banner. Otherwise return {"deduped": False, "repeat": <trailing user-answered streak>, "fp": <fingerprint>}."""
    cand = record(text, "ping", key, ws, kind)
    fp = situation_fingerprint(cand, ws=ws)
    now_ts = time.time() if now is None else now
    cut = now_ts - window
    snap = _matching_pings(load(), fp)
    if not snap or not _dedupable(snap[-1], cut):
        return {"deduped": False, "repeat": _user_answered_streak(snap), "fp": fp}
    with book() as recs:
        matching = _matching_pings(recs, fp)
        latest = matching[-1] if matching else None
        if latest is not None and _dedupable(latest, cut):
            still_open = is_open(latest)
            latest["asked"] = (latest.get("asked") or 1) + 1
            latest["last_ts"] = int(now_ts)
            latest.setdefault("situation", fp)
            old_key = latest.get("key")
            reopened = not still_open and str(latest.get("closed") or "").startswith("resolved:")
            if reopened:
                latest["closed"] = None
                latest.pop("closed_ts", None)
                if key:
                    latest["key"] = key
            if (still_open or reopened) and cand.get("sha"):
                latest["sha"] = cand["sha"]
            return {"deduped": True, "id": latest["id"], "asked": latest["asked"],
                    "open": still_open or reopened, "reopened": reopened,
                    "old_key": old_key, "key": latest.get("key"), "fp": fp,
                    "question": latest.get("question") or cand["question"],
                    "options": latest.get("shown") or latest.get("options") or cand["options"]}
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
    if any(old.get(f) != new.get(f) for f in FIELDS):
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
    import asks  # noqa: PLC0415
    return (time.time() - r["answered"] <= asks.LATE_SECS and _same_ping(r, rec, held=held)
            and (asks.chosen(r) or {}).get("id") in ("park", "fresh"))


def asked(text, via="ping", key=None, ws=(), kind=None, chat=None, proposal=None, infer_ws=True, extra=None):
    """Greenlight asked something. Returns the record's id. A newer ping on the same key supersedes the open one;
    chat questions remain independently answerable. The same open ping asked again isn't recorded twice.
    chat: which chat asked (chat.py's CHAT_DIR name, a second L1 window's); None: the main one."""
    rec = record(text, via, key, ws, kind, infer_ws=infer_ws) | ({"chat": chat} if chat else {}) | ({"proposal": proposal} if proposal else {}) | (extra or {})
    if via == "ping":
        rec.setdefault("situation", situation_fingerprint(rec, ws=ws))
        rec.setdefault("asked", 1)
        rec.setdefault("last_ts", rec["ts"])
        rec.setdefault("repeat", 0)
    held = (next(((r.get("next") or {}).get("asked") for r in rows() if r.get("id") == rec.get("worktree_id")), None)
            if via == "ping" and rec.get("loop_snapshot") else None)
    with book() as recs:
        for r in recs:
            if via == "ping" and rec.get("loop_snapshot") and r["via"] == via and _pending_loop(r, rec, held=held):
                return _reuse_loop(recs, r, key, rec)
            if not is_open(r) or r["via"] != via:
                continue
            if via == "ping" and _same_ping(r, rec, held=held):
                if rec.get("loop_snapshot"):
                    return _reuse_loop(recs, r, key, rec)  # keep the actions and labels the user actually saw
                r["kind"] = rec["kind"]
                # this asking's answers and writer's confidence, which run_answers and the audit read; raw stays the first caller's,
                # which orchestrate._open_question_matches compares (asks.write_for asks again with the written text)
                r.update({f: v for f, v in (extra or {}).items() if f != "raw"})
                if proposal:
                    r["proposal"] = proposal
                else:
                    r.pop("proposal", None)
                return r["id"]
            if via == "ping" and (_new_attempt(r, rec) or (key and _owns_key(r, key)) or (key is None and r["key"] is None and r["question"] == rec["question"])):
                r["closed"] = "superseded"
                r["closed_ts"] = int(time.time())
        # Inbox replies quote the question alone. Leave the original quote bound to its record.
        if rec.get("loop_breaker") and any(r["question"] == rec["question"] for r in recs):
            rec["question"] += f'\n\nDiagnostic {rec["id"]}'
        recs.append(rec)
    return rec["id"]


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


def settle(r, text, via, now=False):
    """Record the answer. now: its workspace's micro-tick is due at once (deliver: the tick carries it out), not debounced."""
    t = time.time()  # answered_ns orders answers within one second (tasks.py: an answer just after a task starts)
    ns = int(t) * 1_000_000_000 + round((t - int(t)) * 1_000_000_000)
    r.update(answer=text, answered=ns // 1_000_000_000, answered_ns=ns, answer_via=via, choice=choice(r["options"], text),
             closed=None)
    _pick(r, text)
    with contextlib.suppress(Exception):  # an answer moves its workspace within a minute, not at the next scheduled tick
        import microtick  # noqa: PLC0415 - stdlib + diag only, like this module
        if not microtick.orchestrator_enabled():
            return
        ids = {w.get("worktree_id") for w in [r, *(r.get("workspaces") or [])]} - {None}
        for row in rows():
            if row.get("id") in ids and row.get("path"):  # greenlight answering itself counts toward CHAIN_MAX
                microtick.enqueue(row["path"], "auto_answer" if via == "auto" else "answer", blocking=now, immediate=now)


def chat_reply_target(message, recs=None, chat=None):
    """Find the exact open chat card named by a reply, including repeated wording."""
    match = re.search(r'(?m)^\(Replying to your chat question #(\d{1,5})(?:@([0-9a-f]+-[0-9a-f]+))?: "', message)
    if not match:
        return None
    if recs is None:
        recs = load()
    waiting = [r for r in recs if r["via"] == "chat" and is_open(r) and r.get("chat") == chat]
    candidates = [(r, message[match.start() + len(head):].strip()) for r in waiting
                  if message.startswith(head := f'{match[0]}{r["question"]}")\n', match.start())
                  and message[len(head) + match.start():].strip()]
    if match[2]:
        return next(((r, answer) for r, answer in candidates if r["id"] == match[2]), None)
    index = int(match[1]) - 1
    return candidates[index] if 0 <= index < len(candidates) else None


def _quoted(message, prefix, recs):
    """(record, answer) of the unanswered ping a reply quotes, or None."""
    pings = [r for r in recs if r["via"] == "ping" and r["answer"] is None]
    # the question is quoted whole and may itself hold quotes and newlines: match it against what was asked
    for r in sorted(pings, key=lambda r: (is_open(r), r["ts"]), reverse=True):  # an open one first, then a closed one answered late
        head = f'{prefix}{r["question"]}")\n'
        if message.startswith(head) and message[len(head):].strip():
            return r, message[len(head):].strip()
    return None


def reply_of(message):
    """A chat message without the app's own notes above a reply ("(Greenlight, not typed by the user: …)" lines: where the user
    was, voice). Only those: a reply quoted further down (pasted, an agent's words) is no answer."""
    lines = message.strip().split("\n")
    while len(lines) > 1 and lines[0].startswith("(Greenlight") and not lines[0].startswith(tuple(REPLY.values())):
        lines.pop(0)
    return "\n".join(lines)


def _said(act):
    return f"{act['label']}: {act['does']}" if act.get("does") else f"{act['label']}: noted."


def _stale_diagnostic(rec):
    """Chief has no run_answers tick to validate the diagnostic before an answer resets the budget."""
    if not rec.get("loop_breaker"):
        return None
    import asks  # noqa: PLC0415
    try:
        asks._still_current({"id": rec.get("worktree_id"), "branch": rec.get("branch"), "goal": rec.get("goal"),
                             "next": {"step": rec.get("step")}, "mr": {"sha": rec.get("sha")},
                             "_loop_snapshot": rec.get("loop_snapshot", {})})
    except asks.StaleAnswer as exc:
        return str(exc)
    return None


def deliver(message):
    """The app's answer to a ping, recorded before any chat turn so the dashboard hears at once what became of it:
    {"did": "tick", "said", "agent"}: the tick carries it out, due now (agent: an agent gets work from it); {"did": "chief"}: Chief
    acts on it, so the app sends it to the chat as well (recorded already unless it isn't a ping's); {"did": "stale", "why"}: not
    recorded, that question no longer stands. Its head and goal are checked again when the tick carries it out (asks.run_answers)."""
    import asks  # noqa: PLC0415
    import microtick  # noqa: PLC0415
    message = reply_of(message)
    via, prefix = next(((v, p) for v, p in REPLY.items() if message.startswith(p)), (None, None))
    with book() as recs:
        hits = [r for r in recs if via and r["via"] == "ping" and message.startswith(f'{prefix}{r["question"]}")\n')]
        r = max(hits, key=lambda r: (is_open(r), r["ts"]), default=None)  # an open one first, then the newest
        answer = message[len(f'{prefix}{r["question"]}")\n'):].strip() if r else ""
        if not r or not answer:
            return {"did": "chief"}  # a chat question's, or one asked before its record: Chief's turn records it (heard)
        if r["answer"] is not None and r["answer"] != answer:
            return {"did": "stale", "why": "it was already answered"}
        if r["answer"] is None and r["closed"]:
            return {"did": "stale", "why": str(r["closed"]).removeprefix("resolved: ")}
        tick = asks.by_tick(_pick(dict(r), answer)) and microtick.orchestrator_enabled()
        if r["answer"] is None and not tick and (why := _stale_diagnostic(r)):
            return {"did": "stale", "why": why}
        if r["answer"] is None:  # else a retry of what's recorded: it stands, and runs once (run_answers claims it)
            settle(r, answer, via, now=tick)
        act = asks.chosen(r)
    if not tick:
        return {"did": "chief", "id": r["id"]}
    with contextlib.suppress(Exception):
        import auto  # noqa: PLC0415
        auto.drain_microticks()  # the tick that carries it out starts now, not at the next minute's timer
    return {"did": "tick", "id": r["id"], "said": _said(act), "agent": act["id"] in ("tell", "fix", "verify", "fresh")}


def tick_answer(message):
    """A reply that picks an answer the orchestrator's tick carries out: recorded here, and what it does returned for the chat to
    say, so no Chief turn acts on it as well. None: a reply for Chief (typed words, a kind the tick doesn't read, no orchestrator)."""
    import asks  # noqa: PLC0415
    import microtick  # noqa: PLC0415
    message = reply_of(message)
    via, prefix = next(((v, p) for v, p in REPLY.items() if message.startswith(p)), (None, None))
    if not via or not microtick.orchestrator_enabled():
        return None
    with book() as recs:
        hit = _quoted(message, prefix, recs)
        if not hit or not is_open(hit[0]) or not asks.by_tick(_pick(dict(hit[0]), hit[1])):
            return None
        settle(hit[0], hit[1], via)
        act = asks.chosen(hit[0])
    return _said(act)


def heard(message, chat=None):
    """A message from the user arrived in the menubar chat. If it answers a question, write the answer into that
    question's record and return it. Otherwise (plain chat, nothing open) return None."""
    message = reply_of(message)
    if re.search(r'(?m)^\(Replying to your chat question #', message):
        with book() as recs:
            target = chat_reply_target(message, recs, chat)
            if target:
                r, answer = target
                settle(r, answer, "chat")
                return r
        return None
    for via, prefix in REPLY.items():
        if not message.startswith(prefix):
            continue
        with book() as recs:
            if hit := _quoted(message, prefix, recs):
                if _stale_diagnostic(hit[0]):
                    return None
                late = not is_open(hit[0])
                settle(hit[0], hit[1], via)
                if late and hit[0].get("acts"):  # closed before you answered: Chief weighs it, the tick never carries it out
                    hit[0]["did"] = "late"
                return hit[0]
            m = REPLY_RE.fullmatch(message)  # asked before this record existed: keep the answer anyway
            if not m or not m[2].strip():
                return None
            if any(r["via"] == "ping" and r["question"] == m[1] and r["answer"] == m[2].strip() for r in recs):
                return None  # the app's deliver() recorded it before this turn
            r = record(m[1], "ping")
            settle(r, m[2].strip(), via)
            recs.append(r)
            return r
    with book() as recs:  # typing (or a chip) answers the open chat question, as in the app's submit()
        waiting = [r for r in recs if r["via"] == "chat" and is_open(r) and r.get("chat") == chat]  # this chat's: another window's Chief asked its own
        if not waiting or not message:
            return None
        settle(waiting[-1], message, "chat")
        return waiting[-1]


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
    with book() as recs:
        matches = [r for r in recs if is_open(r) and r["via"] == ("ping" if ping else "chat") and r["question"] == question
                   and ((ping and r["key"] == key) or (not ping and r.get("chat") == chat))]
        target = (next((r for r in matches if r["id"] == decision_id), None) if decision_id is not None
                  else matches[ordinal - 1] if isinstance(ordinal, int) and 0 < ordinal <= len(matches)
                  else matches[-1] if matches and not ordinal else None)
        if target:
            target["closed"] = reason
            target["closed_ts"] = int(time.time())
            return target
    return None


T1, T2 = 0.95, 0.65  # autonomy.py's tiers: auto-answer at T1+, preselect at T2+


def band(p):
    return "auto" if p >= T1 else "suggest" if p >= T2 else "ask"


def calibrate(recs=None):
    """Empirical accuracy of autonomy.py's proposals, per kind: {kind: {n, right, acc, bands: {auto|suggest|ask: {n, right, acc}}}}.
    Right: you picked the proposed option. An auto answer is measured only when the user answers its re-ask."""
    recs = load() if recs is None else recs
    f = STATE / "autonomy.jsonl"
    reasked = {}
    if f.exists():
        for line in f.read_text().splitlines():
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("undone"):
                reasked[e.get("record")] = e.get("reasked_record")
    by_id = {r["id"]: r for r in recs}
    out: dict = {}
    for r in recs:
        prop = r.get("proposal")
        if not prop or r["answer"] is None:
            continue
        verdict = by_id.get(reasked.get(r["id"])) if r["answer_via"] == "auto" else r
        if verdict is None or verdict["answer"] is None:
            continue
        right = verdict["choice"] == prop["index"]
        k = out.setdefault(r["kind"], {"n": 0, "right": 0, "bands": {b: {"n": 0, "right": 0} for b in ("auto", "suggest", "ask")}})
        for s in (k, k["bands"][band(prop["prob"])]):
            s["n"] += 1
            s["right"] += right
    for k in out.values():
        for s in [k, *k["bands"].values()]:
            s["acc"] = round(s["right"] / s["n"], 3) if s["n"] else None
    return out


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


def forget_chat(chat=None):
    """The chat was cleared (`chat.py new`): its open questions went with it."""
    with book() as recs:
        for r in recs:
            if is_open(r) and r["via"] == "chat" and r.get("chat") == chat:
                r["closed"] = "resolved: chat cleared"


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
    with book() as recs:
        recs.extend(records)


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
        with book() as recs:
            recs += out
    return out


def main():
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
        for k, v in sorted(cal.items()):
            bands = "  ".join(f"{b} {x['right']}/{x['n']}" for b, x in v["bands"].items() if x["n"])
            print(f"{k:18} {v['right']}/{v['n']} right ({v['acc']:.0%})   {bands}")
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
    main()
