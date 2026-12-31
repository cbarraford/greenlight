"""The phone's own conversation with Chief: what phone_api.py serves of it, and starts in it.

chat.py runs the turns, in a folder of their own (`chat-phone`) and with GREENLIGHT_FROM=phone (phone_origin.py says what that forbids).
Every paired phone shares the conversation. thread.json keeps it: a message is written there before anything starts, so one sent
again, by a phone that never heard back, starts nothing. A reply is read from its turn's log each time, never kept in memory: this
server can restart in the middle of one and lose nothing."""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Container, Iterator
from pathlib import Path
from typing import Any

import auto
import chat_tabs
import decisions
import phone_origin
import _gl.state_io as state_io
from chat_core.approvals import APPROVAL_TTL

KEEP = 100  # messages
KEEP_IDS = 300  # ids of messages already taken: they outlast Clear, so a late retry can't start one over
MAX_REPLY = 20_000
MAX_STEPS = 40
START_SECS = 20
ANSWER_RETRY, RETRY_MAX = 30, 1800  # seconds before an answer no model took is tried again, twice as long each time
START_GRACE = 10  # a turn whose runner isn't on file yet
TIDY_SECS = 3  # a runner tidies up for about 0.1 s after its reply; nothing new is started until it's gone
OVER = frozenset({"done", "failed"})
BUSY = {"did": "busy", "why": "Chief is still on your last message."}
GONE = {"did": "gone", "why": "That tab was closed."}
LOST = "This reply stopped before it finished."
STOPPED = "Stopped"  # chat.py's word for it, for a runner stopped before it could say so
NOT_STARTED = {"did": "failed", "why": "Chief couldn't be started on the host."}
LISTS = ("messages", "ids", "denied", "stopped_untaken")  # what thread.json holds
OWN = frozenset({"model", "accepted", "took"})  # of a turn, for this module only
CHAT = Path(__file__).resolve().with_name("chat.py")
# What Chief writes for the Mac's screen: its marks (StageProtocol.swift reads them there), and a drawing
MARKS = re.compile(r"\[(?:hexe?s?|task|voice|console|open|chat|stage):(?:[^\[\]\n]|\[[^\[\]\n]*\])*(?:\]|$)", re.I | re.M)
STAGE = re.compile(r"```[ \t]*stage(?![A-Za-z0-9]).*?(?:```|\Z)", re.I | re.S)
SCREEN = re.compile(r"^[ \t]*\[screen\][ \t]*$", re.I | re.M)
HALF = re.compile(r"\[[a-z]*\Z|(?:^|\n)[ \t]*`{0,3}(?:o|op|opt|opti|optio|option|options|options:[^\n]*)\Z", re.I)  # a mark or an Options line still being written


_tries: dict[str, int] = {}  # of an answer no model took


def folder(tab_id: str | None = None) -> Path:
    return chat_tabs.phone_dir(tab_id or chat_tabs.MAIN_ID)


def _target_tab(tab_id: str | None) -> tuple[str | None, dict[str, Any] | None]:
    """Validate and resolve a mutating operation's target tab. None tab_id uses the host's first tab."""
    if tab_id is not None:
        if not chat_tabs.valid_id(tab_id):
            raise ValueError("Unknown tab id.")
        if not chat_tabs.has_tab(tab_id):
            return None, dict(GONE)
        return tab_id, None
    return chat_tabs.resolve(None)[0], None


def _whole(doc: Any) -> bool:
    """Whether this can be used as it is, by this module and by the app, which refuses a conversation that lacks a field."""
    def has(d: Any, **types: type) -> bool:
        return isinstance(d, dict) and all(type(d.get(k)) is t for k, t in types.items())

    def strings(d: dict[str, Any], key: str) -> bool:
        return isinstance(d.get(key, []), list) and all(isinstance(v, str) for v in d.get(key, []))

    def reply(r: Any) -> bool:
        return has(r, turn=str, rev=int, state=str, text=str, status=str, steps=list, options=list, approvals=list, model=str, accepted=bool, took=bool) and strings(
            r, "options") and all(has(i, id=str, tool=str, what=str, held=bool) for i in r["approvals"]) and all(has(i, title=str) for i in r["steps"])

    def message(m: Any) -> bool:
        return has(m, id=str, kind=str, text=str) and type(m.get("at")) in (int, float) and strings(m, "denied") and (
            "reply" not in m or has(m, turn=str) and reply(m["reply"]))
    return (isinstance(doc, dict) and isinstance(doc.get("messages", []), list) and all(map(message, doc.get("messages", [])))
            and strings(doc, "ids") and strings(doc, "denied") and strings(doc, "stopped_untaken"))


def _load(f: Path) -> dict[str, Any]:
    try:
        doc = json.loads(f.read_text())
    except FileNotFoundError:
        doc = {}
    except ValueError:
        doc = None
    if not _whole(doc):  # torn or edited by hand: a copy is kept, and the conversation starts over
        state_io.set_aside(f, _whole)
        doc = {}
    return {k: [] for k in LISTS} | doc


def _forget(doc: dict[str, Any], mid: str) -> None:
    """As if this message was never sent: nothing came of it, so it may be sent again, with the denials it carried."""
    doc["denied"] = [d for m in doc["messages"] if m["id"] == mid for d in m.get("denied", [])] + doc["denied"]
    doc["messages"] = [m for m in doc["messages"] if m["id"] != mid]
    doc["ids"] = [i for i in doc["ids"] if i != mid]
    doc["stopped_untaken"] = [i for i in doc["stopped_untaken"] if i != mid]


def _unspent(doc: dict[str, Any]) -> None:
    """An approval chat.py turned down before it ran anything (a usage limit, say) goes back to being asked, with the reason."""
    asked, m = doc["messages"][-2:] if len(doc["messages"]) > 1 else ({}, {})
    if m.get("kind") == "allowed" and (r := m.get("reply")) and r.get("accepted") is False:
        asked.pop("decided", None)
        asked["why"] = r["text"]
        _forget(doc, m["id"])


@contextlib.contextmanager
def _thread_inner(tab_id: str = chat_tabs.MAIN_ID) -> Iterator[dict[str, Any]]:
    """thread.json under root/thread.lock (caller holds chat_tabs.tab_lock_path(tab_id))."""
    root = folder(tab_id)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = root / "thread.json"
    with state_io.file_lock(root / "thread.lock"):
        doc = _load(f)
        for m in doc["messages"]:
            if m.pop("starting", None):
                m["lost"] = "unsure"
            if m.get("turn") and not m.get("reply") and (r := read_turn(m["turn"], tab_id))["state"] in OVER:
                m["reply"] = r
                m["reply_at"] = round(time.time(), 3)
        _unspent(doc)
        try:
            yield doc
        finally:
            after = json.dumps(doc)
            if after != (f.read_text(errors="replace") if f.exists() else json.dumps({k: [] for k in LISTS})):  # what's on disk: _start writes too
                state_io.write_private_atomic(f, after)


@contextlib.contextmanager
def _thread(tab_id: str = chat_tabs.MAIN_ID) -> Iterator[dict[str, Any]]:
    """thread.json, under its lock and written back: {"messages": [{id, kind, text, at, by?, about?, turn?, reply?, reply_at?, lost?, decided?, why?, stopped?, denied?}],
    "ids": [...], "denied": [...]}. A message being started holds the lock, so one still `starting` here was cut off by a restart."""
    with state_io.file_lock(chat_tabs.tab_lock_path(tab_id)), _thread_inner(tab_id) as doc:
        yield doc


# ---- a reply, from its turn's log

def _log(tid: str, tab_id: str = chat_tabs.MAIN_ID) -> Path:
    return folder(tab_id) / "turns" / f"{tid}.jsonl"


def _stop_mark(tid: str, tab_id: str = chat_tabs.MAIN_ID) -> Path:
    """There once stop() goes after this turn: a runner killed as it starts writes nothing, and its message may be forgotten (_unspent)."""
    return _log(tid, tab_id).with_suffix(".stopped")


def _logs(tab_id: str = chat_tabs.MAIN_ID) -> set[Path]:
    return set((folder(tab_id) / "turns").glob("*.jsonl"))


def _alive(tid: str, tab_id: str = chat_tabs.MAIN_ID) -> bool:
    """chat.runner_alive, for this folder: chat.py fixes its own when it's imported."""
    try:
        rec = json.loads(_log(tid, tab_id).with_suffix(".json").read_text())
        pid = int(rec["pid"])
        if rec.get("birth"):
            cur = auto.process_start(pid)
            return state_io.pid_alive(pid) if cur is None else cur == rec["birth"]
        return state_io.pid_alive(pid)
    except (OSError, ValueError, KeyError, TypeError):
        with contextlib.suppress(OSError):
            return time.time() - _log(tid, tab_id).stat().st_mtime < START_GRACE
        return False


def _events(tid: str, tab_id: str = chat_tabs.MAIN_ID) -> list[dict[str, Any]]:
    # ponytail: the whole log each time; keep an offset per turn if long verbose ones get slow
    try:
        raw = _log(tid, tab_id).read_bytes()
    except OSError:
        return []
    out = []
    for line in raw.split(b"\n")[:-1]:  # the last piece may still be on its way
        with contextlib.suppress(ValueError):
            if isinstance(e := json.loads(line), dict):
                out.append(e)
    return out


def clean(text: str, live: bool = False) -> tuple[str, list[str]]:
    """(the words, the choices under them). live: more is coming, so half a mark or half a list of choices is hidden."""
    text = MARKS.sub("", STAGE.sub("", text))
    if live:
        text = HALF.sub("", text)
    gist, *rest = SCREEN.split(text, maxsplit=1)
    (gist, options), (more, others) = decisions.split_options(gist), decisions.split_options(rest[0] if rest else "")
    options = [] if live else options + others
    parts = [more, gist] if options and "?" in gist else [gist, more]  # a question goes over its own buttons
    words = "\n\n".join(p for p in parts if p)
    return re.sub(r"\n{3,}", "\n\n", words)[:MAX_REPLY], options


# Preserve main-tab call arity so existing phone_chief test monkeypatches keep working alongside per-tab calls.
def _is_alive(tid: str, tab_id: str) -> bool:
    return _alive(tid) if tab_id == chat_tabs.MAIN_ID else _alive(tid, tab_id)


def _is_running(doc: dict[str, Any], tab_id: str) -> bool:
    return _running(doc) if tab_id == chat_tabs.MAIN_ID else _running(doc, tab_id)


def read_turn(tid: str, tab_id: str = chat_tabs.MAIN_ID) -> dict[str, Any]:
    """{turn, rev, state: running|done|failed, text, status, steps: [{title, ok}], options, approvals: [{id, tool, what, held}]}.
    `rev` grows with the log. What a command printed stays on the host."""
    alive = _is_alive(tid, tab_id)  # before the log: one that ends between the two is read once more, not called lost
    text, status, model, accepted, took, done = "", "", "", False, False, None
    steps: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    events = _events(tid, tab_id)
    for e in events:
        kind = e.get("e")
        took = took or kind in ("text", "step")
        if kind == "text":
            text += str(e.get("delta") or "")
        elif kind == "text_reset":
            text = ""
        elif kind == "status":
            status = str(e.get("text") or "")
        elif kind == "start":
            model = ":".join(str(v) for v in (e.get("engine"), e.get("model")) if v and v != "default")
        elif kind == "step":
            steps[str(e.get("id"))] = {"title": str(e.get("title") or "")[:120], "ok": None}
        elif kind == "step_done" and (s := steps.get(str(e.get("id")))):
            s["ok"] = e.get("ok") is not False
        elif kind == "approval":
            items = [{"id": i["id"], "tool": str(i.get("tool") or ""), "what": str(i.get("what") or ""), "held": i.get("kind") == "blocked"} for i in e.get("items") or []]
        elif kind == "approval_accepted":
            accepted = True
        elif kind == "done":
            done = e
    state = "running" if done is None and alive else "done" if done and done.get("ok") else "failed"
    words, options = clean(str(done.get("text") or "") or text if done else text, live=state == "running")
    if done and (done.get("question_status") == "expired" or options and done.get("question_status") == "none"):
        options = []
    # "start" comes before the CLI is even launched. With no word on how it ended, a model may still be at it.
    took = took or bool(done and done.get("ok")) or done is None and not alive and bool(model)
    if done is None and not alive:
        words, options = (STOPPED, []) if _stop_mark(tid, tab_id).exists() else ("\n\n".join(p for p in (words, LOST) if p), options)
    return {"turn": tid, "rev": len(events) + (state in OVER), "state": state, "text": words, "status": status if state == "running" else "",
            "steps": list(steps.values())[-MAX_STEPS:], "options": options, "approvals": items if done else [], "model": model, "accepted": accepted,
            "took": took}


def _public(r: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in r.items() if k not in OWN}


def _shown(m: dict[str, Any], tab_id: str = chat_tabs.MAIN_ID) -> dict[str, Any]:
    r = m.get("reply") or (read_turn(m["turn"], tab_id) if m.get("turn") else None)
    return {"id": m["id"], "kind": m["kind"], "text": m["text"], "at": m["at"], "about": m.get("about") or "", "lost": m.get("lost"), "decided": m.get("decided"),
            "why": m.get("why"), "reply": _public(r) if r else None}


def _tab_summary(tab: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    tid = str(tab["id"])
    running = _is_running(doc, tid)
    last = doc["messages"][-1] if doc["messages"] else {}
    r = last.get("reply") or {}
    asking = _asking(doc, tid) or (r.get("state") == "done" and bool(r.get("options")) and not last.get("stopped"))
    reply_at = 0.0
    for m in reversed(doc["messages"]):
        if m.get("reply"):
            raw_at = m.get("reply_at") or m.get("at") or 0
            reply_at = float(raw_at) if isinstance(raw_at, int | float) else 0.0
            break
    return {"id": tid, "title": str(tab["title"]), "running": running, "asking": asking, "reply_at": reply_at}


def _has_thread_files(tab_id: str) -> bool:
    root = folder(tab_id)
    return (root / "thread.json").exists() or (root / "thread.lock").exists()


@contextlib.contextmanager
def _thread_existing(tab_id: str) -> Iterator[dict[str, Any] | None]:
    """Read an existing tab's thread under tab_lock without recreating a deleted tab directory."""
    with state_io.file_lock(chat_tabs.tab_lock_path(tab_id)):
        if not _has_thread_files(tab_id):
            yield None
            return
        with _thread_inner(tab_id) as doc:
            yield doc


def _tab_state(tab: dict[str, Any]) -> dict[str, Any]:
    """Summary of one tab for the tab strip: running, asking (open options or pending approval), and latest finished reply_at."""
    tid = str(tab["id"])
    if (folder(tid) / "thread.json").exists():
        with _thread_existing(tid) as doc:
            if doc is not None:
                return _tab_summary(tab, doc)
    return {"id": tid, "title": str(tab["title"]), "running": False, "asking": False, "reply_at": 0.0}


def thread(tab_id: str | None = None) -> dict[str, Any]:
    if tab_id is not None and not chat_tabs.valid_id(tab_id):
        raise ValueError("Unknown tab id.")
    for _ in range(chat_tabs.MAX_TABS + 2):
        tabs, sel, seq, rev = chat_tabs.state()
        active_tab = next((t for t in tabs if tab_id is not None and t["id"] == tab_id), tabs[0])
        tid = str(active_tab["id"])
        with _locked_thread(None, tid, require_tab=True) as (doc, _a, _k):
            if doc is None:
                continue  # tab closed between state() and tab_lock: retry against surviving tabs without recreating its dir
            msgs = [_shown(m, tid) for m in doc["messages"]]
            active_summary = _tab_summary(active_tab, doc)
        # Summarize other tabs AFTER releasing tid's lock so concurrent refreshes on different tabs never AB-BA deadlock.
        tab_list = [active_summary if t["id"] == tid else _tab_state(t) for t in tabs]
        return {"tab": tid, "tabs": tab_list, "tabs_rev": rev, "selected": sel, "select_seq": seq, "messages": msgs}
    raise RuntimeError("Tab list changed concurrently while reading Chief thread.")


def waiting_all() -> list[str]:
    """All message ids whose replies currently wait for approval (non-expired, across all tabs)."""
    out: list[str] = []
    for t in chat_tabs.load():
        tid = str(t["id"])
        if not (folder(tid) / "thread.json").exists():  # looked at every few seconds, also on a host nobody chats with
            continue
        with _thread_existing(tid) as doc:
            if doc is None or not _asking(doc, tid):
                continue
            m = doc["messages"][-1]
            mid = str(m["id"])
            out.append(mid if tid == chat_tabs.MAIN_ID else f"{tid}:{mid}")
    return out


def waiting() -> str | None:
    """The first message whose reply waits for you to allow something, if one does (across all tabs)."""
    ids = waiting_all()
    return ids[0] if ids else None


def _turn_tab(tid: str, tab_id: str | None) -> str | None:
    if tab_id is not None:
        if not chat_tabs.valid_id(tab_id):
            raise ValueError("Unknown tab id.")
        return tab_id if _log(tid, tab_id).exists() else None
    for t in chat_tabs.load():
        cand = str(t["id"])
        if _log(tid, cand).exists():
            return cand
    return None


def wait(tid: str, after: int, stopped: threading.Event, secs: float = 20, tab_id: str | None = None,
         tabs_rev: int | None = None) -> dict[str, Any] | None:
    """The turn once it's past `after`, or when `tabs_rev` advances, or when `secs` are up. None: no such turn."""
    owner = _turn_tab(tid, tab_id)
    if owner is None:
        return None
    end, was, looked = time.monotonic() + secs, -1, 0.0
    reg_fp = chat_tabs.registry_stat() if tabs_rev is not None else None
    cur_rev = chat_tabs.rev() if tabs_rev is not None else 0
    while True:
        try:
            size, now = _log(tid, owner).stat().st_size, time.monotonic()
        except FileNotFoundError:
            return None
        over = now >= end or stopped.is_set()
        tab_changed = False
        if tabs_rev is not None:
            fp = chat_tabs.registry_stat()
            if fp != reg_fp:
                reg_fp = fp
                cur_rev = chat_tabs.rev()
            tab_changed = cur_rev > tabs_rev
        if size != was or over or tab_changed or now - looked > 2:  # nothing is written when a runner dies, so look now and then
            was, looked, r = size, now, read_turn(tid, owner)
            if r["rev"] > after or r["state"] in OVER or over or tab_changed:
                out = _public(r)
                if tabs_rev is not None:
                    tabs, sel, seq, rev = chat_tabs.state()
                    out["tabs"] = [_tab_state(t) for t in tabs]
                    out["tabs_rev"] = rev
                    out["selected"] = sel
                    out["select_seq"] = seq
                return out
        stopped.wait(0.15)


# ---- what the phone does

def _chat(*args: str, tab_id: str = chat_tabs.MAIN_ID) -> subprocess.Popen[str]:
    env = {k: v for k, v in os.environ.items() if k != "GREENLIGHT_ONLY"} | {"CHAT_DIR": str(folder(tab_id)), phone_origin.ENV: "phone"}
    return subprocess.Popen([sys.executable, str(CHAT), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)


def _spawn(body: str, args: list[str], tab_id: str = chat_tabs.MAIN_ID) -> str:
    """Start a turn; its id. Its runner is a process of its own, which outlives `chat.py send` and this server."""
    had = _logs(tab_id)
    p = _chat("send", *args, tab_id=tab_id)
    timed_out = threading.Event()

    def give_up() -> None:
        timed_out.set()
        p.kill()
    late = threading.Timer(START_SECS, give_up)
    late.start()
    try:
        assert p.stdin and p.stdout
        with contextlib.suppress(BrokenPipeError):
            p.stdin.write(body)
            p.stdin.close()
        line = p.stdout.readline()
    finally:
        late.cancel()
        p.kill()  # it would only follow the log for us
        p.wait()
        if p.stdout:
            p.stdout.close()
    with contextlib.suppress(ValueError):
        if (first := json.loads(line)).get("e") == "turn":
            return str(first["id"])
    if timed_out.is_set() or _logs(tab_id) - had:
        raise TimeoutError("it didn't say whether it started")
    raise OSError("it gave no turn id")


def _start(doc: dict[str, Any], m: dict[str, Any], body: str, args: list[str], tab_id: str = chat_tabs.MAIN_ID) -> dict[str, Any]:
    """Under the lock: write the message down, then start its turn. One that can't start is as if it was never sent."""
    denied = doc["denied"]
    doc["messages"] = [*doc["messages"], m | {"at": int(time.time()), "starting": True}][-KEEP:]
    doc["ids"] = [*doc["ids"], m["id"]][-KEEP_IDS:]
    state_io.write_private_atomic(folder(tab_id) / "thread.json", json.dumps(doc))  # dying after this line leaves it unsure, never sent twice
    m = doc["messages"][-1]
    try:
        m["turn"] = _spawn(body, [*args, *(["--done", "\n".join(denied)] if denied else [])], tab_id=tab_id)
        m["denied"], doc["denied"] = denied, []
    except TimeoutError:
        m["lost"] = "unsure"  # its runner may be going: never sent twice by itself
    except (OSError, ValueError):
        _forget(doc, m["id"])
        return dict(NOT_STARTED)
    del m["starting"]
    return {"did": "sent"}


def _tidied(tab_id: str = chat_tabs.MAIN_ID) -> None:
    """Give the runner of a reply that's in the moment it needs to go. Not under the lock: reading and Stop don't wait for this."""
    if not (folder(tab_id) / "thread.json").exists():
        return
    with _thread_existing(tab_id) as doc:
        if doc is None:
            return
        turns = [m for m in doc["messages"][-3:] if m.get("turn")]
    end = time.monotonic() + TIDY_SECS
    while all(m.get("reply") for m in turns) and any(_is_alive(m["turn"], tab_id) for m in turns) and time.monotonic() < end:
        time.sleep(0.02)


# Preserve main-tab call arity so existing phone_chief test monkeypatches keep working alongside per-tab calls.
def _run_tidied(tab_id: str) -> None:
    if tab_id == chat_tabs.MAIN_ID:
        _tidied()
    else:
        _tidied(tab_id)


def _run_quick(cmd: str, tab_id: str) -> bool:
    return _quick(cmd) if tab_id == chat_tabs.MAIN_ID else _quick(cmd, tab_id=tab_id)


def _run_start(doc: dict[str, Any], msg: dict[str, Any], body: str, args: list[str], tab_id: str) -> dict[str, Any]:
    if tab_id == chat_tabs.MAIN_ID:
        return _start(doc, msg, body, args)
    return _start(doc, msg, body, args, tab_id=tab_id)


def _running(doc: dict[str, Any], tab_id: str = chat_tabs.MAIN_ID) -> bool:
    # _thread has just read each reply, so one without is still going, whatever its runner did since; and after its reply the runner tidies up (_tidied)
    return any(m.get("turn") and (not m.get("reply") or _is_alive(m["turn"], tab_id)) for m in doc["messages"][-3:])


def _asking(doc: dict[str, Any], tab_id: str = chat_tabs.MAIN_ID) -> bool:
    """Whether the last reply waits for an OK that can still be given: a turn started now would take that away."""
    m = doc["messages"][-1] if doc["messages"] else {}
    if m.get("decided") or not any(not i["held"] for i in (m.get("reply") or {}).get("approvals") or []):
        return False
    try:
        return time.time() - _log(m["turn"], tab_id).stat().st_mtime < APPROVAL_TTL
    except OSError:
        return False


PairedView = Container[str] | tuple[Container[str], Container[str]]
PairedLock = Callable[[], contextlib.AbstractContextManager[PairedView]]


@contextlib.contextmanager
def _locked_thread(paired: PairedLock | None, tab_id: str = chat_tabs.MAIN_ID, *, require_tab: bool = False,
                   existing_only: bool = False) -> Iterator[tuple[dict[str, Any] | None, Container[str] | None, Container[str] | None]]:
    """Take phone.lock (SH) -> tab_lock -> thread.lock (EX), snapshot paired sets, release phone.lock while holding locks.
    Yields doc=None without creating folders when `require_tab` finds the tab closed or `existing_only` finds no thread files."""
    with contextlib.ExitStack() as lock_stack:
        active: Container[str] | None = None
        known: Container[str] | None = None
        with paired() if paired is not None else contextlib.nullcontext() as val:
            lock_stack.enter_context(state_io.file_lock(chat_tabs.tab_lock_path(tab_id)))
            if val is not None:
                active, known = val if isinstance(val, tuple) else (val, val)
            missing = (require_tab and not chat_tabs.has_tab(tab_id)) or (existing_only and not _has_thread_files(tab_id))
            doc: dict[str, Any] | None = None if missing else lock_stack.enter_context(_thread_inner(tab_id))
        yield doc, active, known


def _caller_ok(by: str, active: Container[str] | None) -> bool:
    return active is None or not by or by in active


def _author_revoked(by: str, known: Container[str] | None) -> bool:
    return known is not None and bool(by) and by not in known


def send(mid: str, text: str, *, kind: str = "you", about: str = "", body: str | None = None, by: str = "",
         paired: PairedLock | None = None, tab_id: str | None = None) -> dict[str, Any]:
    """{"did": "sent"}, also when this very message was sent before; "busy": Chief is still on the last one; "failed": nothing was sent;
    "revoked": `by` was unpaired before Chief could take it. `by`: the phone it's from, when `mid` doesn't start with it."""
    tid, err = _target_tab(tab_id)
    if err or tid is None:
        return err or dict(GONE)
    _run_tidied(tid)
    first_msg = False
    with _locked_thread(paired, tid, require_tab=True) as (doc, active, _known):
        if doc is None:
            return dict(GONE)
        if mid in doc["ids"]:
            return {"did": "sent"}
        if active is not None and by not in active:
            return {"did": "revoked"}
        if _is_running(doc, tid) or kind == "answer" and _asking(doc, tid):
            return dict(BUSY)
        first_msg = kind == "you" and not doc["messages"]
        res = _run_start(doc, {"id": mid, "kind": kind, "text": text, **({"about": about} if about else {}), **({"by": by} if by else {})},
                         body if body is not None else text, [], tid)
    if first_msg and res.get("did") == "sent":
        chat_tabs.rename(tid, text, auto=True)
    return res


def decide(mid: str, asked: str, ids: list[str], yes: bool, *, by: str = "", paired: PairedLock | None = None, tab_id: str | None = None) -> dict[str, Any]:
    """Allow or deny what Chief was refused in its reply to `asked`: exactly the calls the phone showed, once, for one more turn."""
    tid, err = _target_tab(tab_id)
    if err or tid is None:
        return err or dict(GONE)
    if yes:
        _run_tidied(tid)
    with _locked_thread(paired, tid, require_tab=True) as (doc, active, _known):
        if doc is None:
            return dict(GONE)
        if mid in doc["ids"]:
            return {"did": "sent"}
        if not _caller_ok(by, active):
            return {"did": "revoked"}
        m = doc["messages"][-1] if doc["messages"] else {}
        items = [i for i in (m.get("reply") or {}).get("approvals") or [] if not i["held"]]
        if m.get("id") != asked or m.get("decided") or not items or sorted(ids) != sorted(i["id"] for i in items):
            return {"did": "changed", "why": "Chief isn't waiting for that any more. Ask again if you still want it."}
        if yes and _is_running(doc, tid):
            return dict(BUSY)
        what = [i["what"] for i in items]
        m.pop("why", None)
        m["decided"] = "allowed" if yes else "denied"
        if not yes:
            doc["denied"] += [f"Denied: {w}" for w in what]
            doc["ids"] = [*doc["ids"], mid][-KEEP_IDS:]
            return {"did": "sent"}
        # The words the Mac app sends (Core.swift), which chat.py's approval path expects
        body = (f"(Greenlight, not typed by the user: they approved what your last turn was denied: {', '.join(f'`{w}`' for w in what)}. An approved command Greenlight "
                "has already run for you, its output below; any other approved call is allowed for this turn only: make it now as it was. Then carry on with what they asked.)")
        model = ["--model", m["reply"]["model"]] if m["reply"].get("model") else []
        res = _run_start(doc, {"id": mid, "kind": "allowed", "text": "\n".join(what)}, body, ["--approve", ",".join(ids), *model], tid)
        if res["did"] == "failed":
            del m["decided"]
        return res


def _quick(cmd: str, tab_id: str = chat_tabs.MAIN_ID) -> bool:
    """Run one of chat.py's commands that isn't a turn. False: it didn't do it."""
    with _chat(cmd, tab_id=tab_id) as p:
        try:
            p.communicate(timeout=START_SECS)
        except subprocess.TimeoutExpired:
            p.kill()
    return p.returncode == 0


def _worker(doc: dict[str, Any], tab_id: str = chat_tabs.MAIN_ID) -> str | None:
    """The phone Chief is working for: the one that sent the last message, or allowed it, until its turn is over or was stopped.
    One that never said whether it started (`lost`) may be going too."""
    m = doc["messages"][-1] if doc["messages"] else {}
    if not m or m.get("stopped") or m.get("reply") and not _is_alive(m["turn"], tab_id):
        return None
    if by := m.get("by"):
        return str(by)
    if m["kind"] != "answer":
        return str(m["id"]).partition(":")[0]
    # Fallback only for an in-flight answer turn started before `by` was recorded on thread messages.
    for r in decisions.load():
        if f"answer-{r.get('id')}-{r.get('answered_ns')}" == m["id"] and r.get("device"):
            return str(r["device"])
    return None


def worker(tab_id: str | None = None) -> str | None:
    tid = chat_tabs.MAIN_ID if tab_id is None else tab_id
    if not _has_thread_files(tid):
        return None
    with _thread_existing(tid) as doc:
        return _worker(doc, tid) if doc is not None else None


def _disk_phone_tabs() -> list[str]:
    """Registered tab IDs plus any chat-phone* directories still on disk (e.g. self-closing tabs)."""
    ids: list[str] = [str(t["id"]) for t in chat_tabs.load()]
    seen = set(ids)
    home = chat_tabs.phone_dir(chat_tabs.MAIN_ID).parent
    if home.is_dir():
        with contextlib.suppress(OSError):
            for entry in home.iterdir():
                if not entry.is_dir():
                    continue
                if entry.name == "chat-phone" and chat_tabs.MAIN_ID not in seen:
                    ids.append(chat_tabs.MAIN_ID)
                    seen.add(chat_tabs.MAIN_ID)
                elif entry.name.startswith("chat-phone-"):
                    cand = entry.name[len("chat-phone-"):]
                    if chat_tabs.valid_id(cand) and cand not in seen:
                        ids.append(cand)
                        seen.add(cand)
    return ids


def workers() -> list[tuple[str, str]]:
    """Every (tab_id, device) pair across registered and on-disk phone tabs where Chief is working."""
    return [(tid, dev) for tid in _disk_phone_tabs() if (dev := worker(tid))]


def _stop_doc(doc: dict[str, Any], tab_id: str) -> tuple[bool, bool]:
    """Stop any live turn in `doc` under its locks. Returns `(ok, had_running_turn)`."""
    last = doc["messages"][-1] if doc["messages"] else {}
    turn = last["turn"] if last.get("turn") and not last.get("reply") else None
    if turn:
        with contextlib.suppress(OSError):  # before it's killed: a phone that follows it reads how it ended without a lock
            _stop_mark(turn, tab_id).touch(mode=0o600)
    ok = False
    try:
        ok = _run_quick("stop", tab_id) and (not turn or _stop_turn(turn, tab_id))
    finally:
        if not ok and turn and not last.get("stopped") and _is_alive(turn, tab_id):  # it goes on, and may yet end some other way
            with contextlib.suppress(OSError):
                _stop_mark(turn, tab_id).unlink()
    return ok, turn is not None


def stop_for_close(tab_id: str) -> bool:
    """Verified stop for a phone tab during chat_tabs.close() (caller already holds close.lock and tab_lock_path(tab_id))."""
    if not _has_thread_files(tab_id):
        return _run_quick("stop", tab_id) if folder(tab_id).exists() else True
    with _thread_inner(tab_id) as doc:
        ok, had_turn = _stop_doc(doc, tab_id)
        if ok and had_turn and doc["messages"]:
            doc["messages"][-1]["stopped"] = True
        return ok


def _cancelled(tid: str, tab_id: str = chat_tabs.MAIN_ID) -> bool:
    try:
        active = json.loads((folder(tab_id) / "turn.active").read_text())
        return active.get("turn") == tid and bool(active.get("cancelled"))
    except (OSError, ValueError):
        return False


def _kill_booting(tid: str, tab_id: str = chat_tabs.MAIN_ID) -> bool:
    """Signal a runner's own process group only after verifying pid, birth time, and group leader identity."""
    try:
        rec = json.loads(_log(tid, tab_id).with_suffix(".json").read_text())
        pid, birth = int(rec["pid"]), rec.get("birth")
        if pid <= 0 or not birth:
            return False
        cur = auto.process_start(pid)
        if cur is None:
            return not state_io.pid_alive(pid)  # lookup failed while alive: fail closed so stop() retries
        if cur != birth:
            return True  # already exited (PID reused)
        if os.getpgid(pid) != pid:
            return False
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


def _stop_turn(tid: str, tab_id: str = chat_tabs.MAIN_ID) -> bool:
    """Ensure a runner that was still booting before chat.py wrote turn.active is stopped. False: still live and not cancelled."""
    if not _is_alive(tid, tab_id) or any(e.get("e") == "done" for e in _events(tid, tab_id)) or _cancelled(tid, tab_id):
        return True
    if not _events(tid, tab_id):
        killed = _kill_booting(tid, tab_id)
        if not _events(tid, tab_id):
            return killed
    return _run_quick("stop", tab_id)  # raced past boot before SIGTERM: cancel cleanly now that turn.active exists


def _stop_target(tab_id: str | None, only: str | None) -> tuple[str | None, bool, dict[str, Any] | None]:
    if only is not None and tab_id is not None:
        if not chat_tabs.valid_id(tab_id):
            raise ValueError("Unknown tab id.")
        return tab_id, False, None
    tid_opt, err = _target_tab(tab_id)
    if err or tid_opt is None:
        return None, True, err or dict(GONE)
    return tid_opt, only is None, None


def stop(of: tuple[str, ...] = (), *, only: str | None = None, by: str = "", paired: PairedLock | None = None,
         tab_id: str | None = None) -> dict[str, Any]:
    """Stop the last message's reply. `of`: only if that message goes by one of these ids. `only`: just what this phone started."""
    tid, require, err = _stop_target(tab_id, only)
    if err or tid is None:
        return err or dict(GONE)
    with _locked_thread(paired, tid, require_tab=require, existing_only=not require) as (doc, active, known):  # held throughout, or this could stop a turn that started meanwhile
        if doc is None:
            return {"did": "stopped"} if not require else dict(GONE)
        if not _caller_ok(by, active):
            return {"did": "revoked"}
        if of and (not doc["messages"] or doc["messages"][-1]["id"] not in of):
            return {"did": "stopped"}
        w = _worker(doc, tid)
        if only is not None and w != only:
            return {"did": "stopped"}  # it ended by itself
        worker_revoked = _author_revoked(w or "", known)
        ok, running = _stop_doc(doc, tid)
        if not ok:
            return {"did": "failed", "why": "Chief couldn't be stopped on the host."}
        for m in doc["messages"][-1:]:
            if only is not None or (running and worker_revoked):
                m["stopped"] = "revoked"  # untaken answers from a revoked phone reopen instead of closing
            elif running and m.get("stopped") != "revoked":
                m["stopped"] = True  # relay doesn't try this one again
    return {"did": "stopped"}


def clear(*, by: str = "", paired: PairedLock | None = None, tab_id: str | None = None) -> dict[str, Any]:
    """Start over. What was sent stays known by its id, but for an answer no model took: relay still has that to hand over."""
    tid, err = _target_tab(tab_id)
    if err or tid is None:
        return err or dict(GONE)
    _run_tidied(tid)
    with _locked_thread(paired, tid, require_tab=True) as (doc, active, known):
        if doc is None:
            return dict(GONE)
        if not _caller_ok(by, active):
            return {"did": "revoked"}
        if _is_running(doc, tid):  # its log goes, and with it whether a model has the answer it carries
            return dict(BUSY)
        if not _run_quick("new", tid):
            return {"did": "failed", "why": "The host couldn't start this over."}
        for m in doc["messages"]:
            if m["kind"] == "answer" and m.get("reply") and not m["reply"]["took"]:
                if m.get("stopped") is not True or _author_revoked(str(m.get("by") or ""), known):
                    _forget(doc, m["id"])
                elif m["id"] not in doc["stopped_untaken"]:
                    doc["stopped_untaken"] = [*doc["stopped_untaken"], m["id"]][-KEEP_IDS:]
        doc["messages"], doc["denied"] = [], []
    chat_tabs.reset_auto_title(tid)
    return {"did": "cleared"}


# ---- answers Chief acts on

def _heard(mid: str, *, by: str = "", paired: PairedLock | None = None, tab_id: str = chat_tabs.MAIN_ID,
           pinned: bool = False) -> bool | None:
    """Whether an answer sent before got to a model. None: not known yet. One that didn't is forgotten, to be sent again.
    Uses `existing_only=True` so checking a tab never recreates a deleted directory."""
    with _locked_thread(paired, tab_id, existing_only=True) as (doc, _active, known):
        if doc is None:
            if not chat_tabs.has_tab(tab_id):
                return True if pinned else None  # pinned tab closed after dispatch -> sent; unpinned closed before -> retry next tick
            return False
        m: dict[str, Any] = next((m for m in doc["messages"] if m["id"] == mid), {})
        if not m.get("turn"):
            if mid in doc["stopped_untaken"] and _author_revoked(by, known):
                _tries.pop(mid, None)
                _forget(doc, mid)
                return False
            return mid in doc["ids"]  # cleared, or cut off as it started: it may have been heard, and is never said twice
        r = m.get("reply") or read_turn(m["turn"], tab_id)
        if r["state"] == "running":
            return None
        if r["took"]:
            _tries.pop(mid, None)
            return True
        if m.get("stopped") == "revoked" or _author_revoked(by, known):
            _tries.pop(mid, None)
            _forget(doc, mid)
            return False
        if m.get("stopped") is True:
            _tries.pop(mid, None)
            return True
        if time.time() - m["at"] < min(ANSWER_RETRY * 2 ** _tries.get(mid, 0), RETRY_MAX):
            return None
        _tries[mid] = _tries.get(mid, 0) + 1
        _forget(doc, mid)
        return False


def _record_relay_tab(r: dict[str, Any], tid: str | None) -> None:
    """Pin (or clear when tid is None) the destination tab on a waiting relay decision so closing that tab never double-delivers elsewhere."""
    with decisions.book() as recs:
        for x in recs:
            if x["id"] == r["id"] and x.get("answered_ns") == r.get("answered_ns") and isinstance(x.get("chief"), dict):
                if tid is None:
                    x.pop("chief_tab", None)
                else:
                    x.setdefault("chief_tab", tid)


def relay(paired: PairedLock) -> None:
    """Hand Chief the oldest answer a phone gave that no tick carries out (decisions.land), and mark it once a model has it. One from
    a phone that is no longer paired goes nowhere: its question is open again, unless Chief already heard it."""
    waiting = [r for r in decisions.load() if (r.get("chief") or {}).get("state") == "waiting"]
    if not waiting:
        return
    r = min(waiting, key=lambda r: r.get("answered_ns") or 0)
    live = bool(r.get("answer") and not r.get("undone"))
    reopen = False
    if live:
        recorded_tab = r.get("chief_tab")
        mid = f"answer-{r['id']}-{r['answered_ns']}"
        by = str(r.get("device") or "")
        tid = str(recorded_tab) if recorded_tab else chat_tabs.resolve(None)[0]
        heard = _heard(mid, by=by, paired=paired, tab_id=tid, pinned=bool(recorded_tab))
        if heard is None:
            return
        if heard is False:
            if not recorded_tab:
                _record_relay_tab(r, tid)
            body = f"{decisions.REPLY['notification']}{r['question']}\")\n{r['answer']}"
            did = send(mid, r["answer"], kind="answer", about=r["question"], body=body, by=by, paired=paired, tab_id=tid)["did"]
            if did in ("gone", "busy", "revoked", "failed"):
                _record_relay_tab(r, None)
                if did == "failed":
                    raise OSError("Chief couldn't be started")
                if did != "revoked":
                    return
                reopen = True
            else:
                return
    with decisions.book() as recs:
        for x in recs:
            if x["id"] == r["id"] and x.get("answered_ns") == r.get("answered_ns") and x.get("chief"):
                if reopen:
                    if x.get("via") == "ping" and not decisions.emit_revoked_reopen(x):
                        raise OSError("Couldn't publish revoked reopen")
                    decisions.undo_answer(x)
                else:
                    x["chief"] = {"state": "sent"}
                    x.pop("chief_tab", None)
