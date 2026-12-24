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
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import auto
import decisions
import phone_origin
import _gl.paths as paths
import _gl.state_io as state_io

KEEP = 100  # messages
KEEP_IDS = 300  # ids of messages already taken: they outlast Clear, so a late retry can't start one over
MAX_REPLY = 20_000
MAX_STEPS = 40
START_SECS = 20
START_GRACE = 10  # a turn whose runner isn't on file yet
OVER = frozenset({"done", "failed"})
BUSY = {"did": "busy", "why": "Chief is still on your last message."}
LOST = "This reply stopped before it finished."
CHAT = Path(__file__).resolve().with_name("chat.py")
# What Chief writes for the Mac's screen: its marks (StageProtocol.swift reads them there), and a drawing
MARKS = re.compile(r"\[(?:hexe?s?|task|voice|console|open|chat|stage):(?:[^\[\]\n]|\[[^\[\]\n]*\])*(?:\]|$)", re.I | re.M)
STAGE = re.compile(r"```[ \t]*stage(?![A-Za-z0-9]).*?(?:```|\Z)", re.I | re.S)
SCREEN = re.compile(r"^[ \t]*\[screen\][ \t]*$", re.I | re.M)
HALF = re.compile(r"\[[a-z]*\Z|(?:^|\n)[ \t]*`{0,3}(?:o|op|opt|opti|optio|option|options|options:[^\n]*)\Z", re.I)  # a mark or an Options line still being written


def folder() -> Path:
    return paths.state_path("chat-phone")


@contextlib.contextmanager
def _thread() -> Iterator[dict[str, Any]]:
    """thread.json, under its lock and written back: {"messages": [{id, kind, text, at, about?, turn?, reply?, lost?, decided?}],
    "ids": [...], "denied": [...]}. A message being started holds the lock, so one still `starting` here was cut off by a restart."""
    folder().mkdir(mode=0o700, parents=True, exist_ok=True)
    f = folder() / "thread.json"
    with state_io.file_lock(folder() / "thread.lock"):
        before = f.read_text() if f.exists() else "{}"
        doc = json.loads(before)
        for k in ("messages", "ids", "denied"):
            doc.setdefault(k, [])
        for m in doc["messages"]:
            if m.pop("starting", None):
                m["lost"] = "unsure"
            if m.get("turn") and not m.get("reply") and (r := read_turn(m["turn"]))["state"] in OVER:
                m["reply"] = r
        try:
            yield doc
        finally:
            if (after := json.dumps(doc)) != before:
                state_io.write_private_atomic(f, after)


# ---- a reply, from its turn's log

def _log(tid: str) -> Path:
    return folder() / "turns" / f"{tid}.jsonl"


def _alive(tid: str) -> bool:
    """chat.runner_alive, for this folder: chat.py fixes its own when it's imported."""
    try:
        rec = json.loads(_log(tid).with_suffix(".json").read_text())
        if rec.get("birth"):
            return bool(auto.process_start(int(rec["pid"])) == rec["birth"])
        return state_io.pid_alive(int(rec["pid"]))
    except (OSError, ValueError, KeyError, TypeError):
        with contextlib.suppress(OSError):
            return time.time() - _log(tid).stat().st_mtime < START_GRACE
        return False


def _events(tid: str) -> list[dict[str, Any]]:
    # ponytail: the whole log each time; keep an offset per turn if long verbose ones get slow
    try:
        raw = _log(tid).read_bytes()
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


def read_turn(tid: str) -> dict[str, Any]:
    """{turn, rev, state: running|done|failed, text, status, steps: [{title, ok}], options, approvals: [{id, tool, what, held}]}.
    `rev` grows with the log. What a command printed stays on the host."""
    alive = _alive(tid)  # before the log: one that ends between the two is read once more, not called lost
    text, status, model, done = "", "", "", None
    steps: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    events = _events(tid)
    for e in events:
        kind = e.get("e")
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
        elif kind == "done":
            done = e
    state = "running" if done is None and alive else "done" if done and done.get("ok") else "failed"
    words, options = clean(str(done.get("text") or "") or text if done else text, live=state == "running")
    if done and (done.get("question_status") == "expired" or options and done.get("question_status") == "none"):
        options = []
    if done is None and not alive:
        words = "\n\n".join(p for p in (words, LOST) if p)
    return {"turn": tid, "rev": len(events) + (state in OVER), "state": state, "text": words, "status": status if state == "running" else "",
            "steps": list(steps.values())[-MAX_STEPS:], "options": options, "approvals": items if done else [], "model": model}


def _shown(m: dict[str, Any]) -> dict[str, Any]:
    r = m.get("reply") or (read_turn(m["turn"]) if m.get("turn") else None)
    return {"id": m["id"], "kind": m["kind"], "text": m["text"], "at": m["at"], "about": m.get("about") or "", "lost": m.get("lost"), "decided": m.get("decided"),
            "reply": {k: v for k, v in r.items() if k != "model"} if r else None}


def thread() -> dict[str, Any]:
    with _thread() as doc:
        return {"messages": [_shown(m) for m in doc["messages"]]}


def waiting() -> str | None:
    """The message whose reply waits for you to allow something, if one does."""
    if not (folder() / "thread.json").exists():  # looked at every few seconds, also on a host nobody chats with
        return None
    with _thread() as doc:
        m = doc["messages"][-1] if doc["messages"] else {}
        return str(m["id"]) if not m.get("decided") and any(not i["held"] for i in (m.get("reply") or {}).get("approvals") or []) else None


def wait(tid: str, after: int, stopped: threading.Event, secs: float = 20) -> dict[str, Any] | None:
    """The turn once it's past `after`, or as it is when `secs` are up. None: no such turn (cleared, or too old)."""
    end, was, looked = time.monotonic() + secs, -1, 0.0
    while _log(tid).exists():
        size, now = _log(tid).stat().st_size, time.monotonic()
        over = now >= end or stopped.is_set()
        if size != was or over or now - looked > 2:  # nothing is written when a runner dies, so look now and then
            was, looked, r = size, now, read_turn(tid)
            if r["rev"] > after or over:
                return {k: v for k, v in r.items() if k != "model"}
        stopped.wait(0.15)
    return None


# ---- what the phone does

def _chat(*args: str) -> subprocess.Popen[str]:
    env = {k: v for k, v in os.environ.items() if k != "GREENLIGHT_ONLY"} | {"CHAT_DIR": str(folder()), phone_origin.ENV: "phone"}
    return subprocess.Popen([sys.executable, str(CHAT), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)


def _spawn(body: str, args: list[str]) -> str:
    """Start a turn; its id. Its runner is a process of its own, which outlives `chat.py send` and this server."""
    p = _chat("send", *args)
    late = threading.Timer(START_SECS, p.kill)
    late.start()
    try:
        assert p.stdin and p.stdout
        with contextlib.suppress(BrokenPipeError):
            p.stdin.write(body)
            p.stdin.close()
        first = json.loads(p.stdout.readline() or "{}")
    finally:
        late.cancel()
        p.kill()  # it would only follow the log for us
        p.wait()
        if p.stdout:
            p.stdout.close()
    if first.get("e") != "turn":
        raise OSError(str(first.get("text") or "it gave no turn id"))
    return str(first["id"])


def _start(doc: dict[str, Any], m: dict[str, Any], body: str, args: list[str]) -> dict[str, Any]:
    """Under the lock: write the message down, then start its turn."""
    denied = doc["denied"]
    doc["messages"] = [*doc["messages"], m | {"at": int(time.time()), "starting": True}][-KEEP:]
    doc["ids"] = [*doc["ids"], m["id"]][-KEEP_IDS:]
    state_io.write_private_atomic(folder() / "thread.json", json.dumps(doc))  # dying after this line leaves it unsure, never sent twice
    m = doc["messages"][-1]
    try:
        m["turn"] = _spawn(body, [*args, *(["--done", "\n".join(denied)] if denied else [])])
        doc["denied"] = []
    except (OSError, ValueError):
        m["lost"] = "failed"
    del m["starting"]
    return {"did": "sent"} if m.get("turn") else {"did": "failed", "why": "Chief couldn't be started on the host."}


def _running(doc: dict[str, Any]) -> bool:
    return any(m.get("turn") and _alive(m["turn"]) for m in doc["messages"][-3:])  # not its reply: the runner tidies up after that


def send(mid: str, text: str, *, kind: str = "you", about: str = "", body: str | None = None) -> dict[str, Any]:
    """{"did": "sent"}, also when this very message was sent before; "busy": Chief is still on the last one; "failed"."""
    with _thread() as doc:
        if mid in doc["ids"]:
            return {"did": "sent"}
        if _running(doc):
            return dict(BUSY)
        return _start(doc, {"id": mid, "kind": kind, "text": text, **({"about": about} if about else {})}, body if body is not None else text, [])


def decide(mid: str, asked: str, ids: list[str], yes: bool) -> dict[str, Any]:
    """Allow or deny what Chief was refused in its reply to `asked`: exactly the calls the phone showed, once, for one more turn."""
    with _thread() as doc:
        if mid in doc["ids"]:
            return {"did": "sent"}
        m = doc["messages"][-1] if doc["messages"] else {}
        items = [i for i in (m.get("reply") or {}).get("approvals") or [] if not i["held"]]
        if m.get("id") != asked or m.get("decided") or not items or sorted(ids) != sorted(i["id"] for i in items):
            return {"did": "changed", "why": "Chief isn't waiting for that any more. Ask again if you still want it."}
        what = [i["what"] for i in items]
        m["decided"] = "allowed" if yes else "denied"
        if not yes:
            doc["denied"] += [f"Denied: {w}" for w in what]
            doc["ids"].append(mid)
            return {"did": "sent"}
        # The words the Mac app sends (Core.swift), which chat.py's approval path expects
        body = (f"(Greenlight, not typed by the user: they approved what your last turn was denied: {', '.join(f'`{w}`' for w in what)}. An approved command Greenlight "
                "has already run for you, its output below; any other approved call is allowed for this turn only: make it now as it was. Then carry on with what they asked.)")
        model = ["--model", m["reply"]["model"]] if m["reply"].get("model") else []
        return _start(doc, {"id": mid, "kind": "allowed", "text": "\n".join(what)}, body, ["--approve", ",".join(ids), *model])


def _quick(cmd: str) -> None:
    p = _chat(cmd)
    try:
        p.communicate(timeout=START_SECS)
    finally:
        p.kill()


def stop() -> dict[str, Any]:
    _quick("stop")
    return {"did": "stopped"}


def clear() -> dict[str, Any]:
    """Start over. What was sent stays known by its id."""
    with _thread() as doc:
        _quick("new")
        doc["messages"], doc["denied"] = [], []
    return {"did": "cleared"}


# ---- answers Chief acts on

def relay() -> bool:
    """Hand Chief the oldest answer a phone gave that no tick carries out (decisions.land). False: there's more to do than it could."""
    waiting = [r for r in decisions.load() if (r.get("chief") or {}).get("state") == "waiting"]
    if not waiting:
        return True
    r = min(waiting, key=lambda r: r.get("answered_ns") or 0)
    if r.get("answer") and not r.get("undone"):
        body = f"{decisions.REPLY['notification']}{r['question']}\")\n{r['answer']}"
        res = send(mid := f"answer-{r['id']}-{r['answered_ns']}", r["answer"], kind="answer", about=r["question"], body=body)
        if res["did"] == "busy":
            return False
        if res["did"] == "failed":  # nothing started: forget it was tried, and try again
            with _thread() as doc:
                doc["messages"] = [m for m in doc["messages"] if m["id"] != mid]
                doc["ids"] = [i for i in doc["ids"] if i != mid]
            raise OSError("Chief couldn't be started")
    with decisions.book() as recs:
        for x in recs:
            if x["id"] == r["id"] and x.get("answered_ns") == r.get("answered_ns") and x.get("chief"):
                x["chief"] = {"state": "sent"}
    return len(waiting) == 1
