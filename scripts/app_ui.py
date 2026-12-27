#!/usr/bin/env python3
"""Ask the Mac app to do something in the Basement, and learn what happened: `pane.py app ...` and `pane.py on HOST ...`.

Only from a Chief reply: the reply's event log is the way to the app. The request goes in a private file
(GREENLIGHT_HOME/ui/<id>.req) and a `{"e": "ui", "id": ...}` line in the log; the app that shows this reply claims the file
(`pane.py _ui claim ID`: a rename, so a reply followed again after a restart never does it twice), does it, reads the
terminal page back, and answers (`pane.py _ui reply ID`). Chief gets the answer, or an error that says whether anything was done.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any

TIMEOUT = 25.0  # the app gives the page 8 s to show it; the rest is two ssh trips and a slow remote command
STALE = 3600
MAX_REPLY = 1 << 20
ID_RE = re.compile(r"[0-9a-f]{32}")
SIMPLE = ("ls", "window", "zoom", "balance", "clear", "back", "forward", "sidebar", "diff")


def _dir() -> Path:
    d = Path(os.environ.get("GREENLIGHT_HOME") or "~/.greenlight").expanduser() / "ui"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def _write(path: Path, text: str) -> None:
    """Whole or not at all: a reader never sees half a file."""
    tmp = path.with_suffix(f".{secrets.token_hex(4)}.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _turn_log() -> str:
    """The event log of the reply this command runs in."""
    chat = os.environ.get("GREENLIGHT_CHAT_DIR") or ""
    try:
        with open(os.path.join(chat, "turn.active"), encoding="utf-8") as fh:
            tid = json.load(fh).get("turn") or ""
    except (OSError, ValueError, AttributeError):
        tid = ""
    if not chat or not isinstance(tid, str) or not ID_RE.fullmatch(tid):
        raise RuntimeError("only Chief can ask the app, while it's replying")
    return os.path.join(chat, "turns", tid + ".jsonl")


def ask(req: dict[str, Any], timeout: float = TIMEOUT) -> dict[str, Any]:
    log, d, rid = _turn_log(), _dir(), secrets.token_hex(16)
    for old in d.iterdir():
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > STALE:
                old.unlink()
    asked, claimed, reply = (d / f"{rid}.{x}" for x in ("req", "claimed", "reply"))
    _write(asked, json.dumps(req))
    try:
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.write(fd, (json.dumps({"e": "ui", "id": rid}) + "\n").encode())  # one write: never inside another event's line
        finally:
            os.close(fd)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if reply.exists():
                res = json.loads(reply.read_text(encoding="utf-8"))
                return res if isinstance(res, dict) else {"ok": False, "error": "the app sent an answer that can't be read"}
            time.sleep(0.05)
        try:
            asked.unlink()  # ours again: from here the app can't claim it
        except FileNotFoundError:
            return {"ok": False, "error": "the app took this but never said how it went: look (`app ls`) before trying again"}
        return {"ok": False, "error": "the app didn't answer, so nothing was done (it's closed, offline or an older version)"}
    finally:
        for f in (asked, claimed, reply):
            f.unlink(missing_ok=True)


def _app_side(verb: str, rid: str) -> int:
    """The app's two calls. claim prints the request once; exit 3 when it's gone: done already, or given up on."""
    if not ID_RE.fullmatch(rid):
        return 2
    asked, claimed = _dir() / f"{rid}.req", _dir() / f"{rid}.claimed"
    if verb == "claim":
        try:
            os.rename(asked, claimed)
            sys.stdout.write(claimed.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return 3
        return 0
    if not claimed.exists():
        return 3
    text = sys.stdin.read(MAX_REPLY + 1)
    _write(_dir() / f"{rid}.reply", text if len(text) <= MAX_REPLY else '{"ok": false, "error": "the answer was too long"}')
    return 0


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pane.py app", description="Drive the Basement on the user's screen, and read back what it shows.")
    sub = p.add_subparsers(dest="op", required=True)
    for op in SIMPLE:
        sub.add_parser(op)
    for op, what in (("show", "TAB"), ("open", "SESSION or workspace"), ("close", "TAB or SESSION")):
        sub.add_parser(op).add_argument("arg", metavar=what)
    new = sub.add_parser("new")
    new.add_argument("arg", nargs="?", default="", metavar="workspace")
    new.add_argument("--set", dest="opt", action="store_const", const="set", default="")
    split = sub.add_parser("split")
    split.add_argument("arg", nargs="?", default="", metavar="SESSION")
    split.add_argument("--down", dest="opt", action="store_const", const="down", default="")
    ren = sub.add_parser("rename")
    ren.add_argument("arg", metavar="TAB")
    ren.add_argument("opt", metavar="NAME")
    return p


def main(argv: list[str]) -> int:
    kind, rest = argv[0], argv[1:]
    if kind == "_ui":
        return _app_side(rest[0], rest[1]) if len(rest) == 2 and rest[0] in ("claim", "reply") else 2
    if kind == "on":
        if len(rest) < 2:
            raise RuntimeError("usage: pane.py on HOST ls|capture|send|key [ARGS]")
        res = ask({"op": "on", "host": rest[0], "argv": rest[1:]})
        sys.stdout.write(str(res.get("out") or ""))
    else:
        a = _parser().parse_args(rest)
        res = ask({"op": a.op, "arg": getattr(a, "arg", ""), "opt": getattr(a, "opt", "")})
        if res.get("ok"):
            print(json.dumps({k: v for k, v in res.items() if k != "ok"}, indent=1, ensure_ascii=False))
    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or "it didn't work"))
    return 0
