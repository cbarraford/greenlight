#!/usr/bin/env python3
"""Shared Chief chat tabs on this host: kept in chat-tabs.json so Mac and iPhone see the same tabs.

  chat_tabs.py list                       {"tabs": [...], "selected": ..., "select_seq": ...}
  chat_tabs.py add [--title T] [--select] add a tab and print {"ok": true, "tab": ..., "tabs": ...}
  chat_tabs.py close <id>                 close a tab, stop/clear its chats, and print {"ok": true, "tabs": ...}
  chat_tabs.py rename <id> <title>        rename a tab and print {"ok": true, "tabs": ...}
  chat_tabs.py select <id>                change the selected tab on Mac and iPhone (and live chat)
  chat_tabs.py auto-title <id> <text>     set an initial title from a tab's first message if still default
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag
import greenlight
import _gl.paths as paths
import _gl.state_io as state_io

MAIN_ID = "main"
DEFAULT_TITLE = "Main"
TAB_ID_RE = re.compile(r"^(?:main|tab-[1-9][0-9]{0,9})$")
MAX_TABS = 12
MAX_TITLE = 40
AUTO_TITLE_MAX = 24
CLEANUP_SECS = 15
CHAT = Path(__file__).resolve().with_name("chat.py")


def valid_id(tab_id: Any) -> bool:
    """True when `tab_id` is a valid shared tab identifier ('main' or 'tab-<n>')."""
    return isinstance(tab_id, str) and TAB_ID_RE.fullmatch(tab_id) is not None


def default_title_for(tab_id: str) -> str:
    if tab_id == MAIN_ID:
        return DEFAULT_TITLE
    if tab_id.startswith("tab-") and tab_id[4:].isdigit():
        return f"Tab {int(tab_id[4:]) + 1}"
    return DEFAULT_TITLE


def clean_title(raw: Any, default: str = "") -> str:
    if not isinstance(raw, str):
        return default
    cleaned = " ".join("".join(c if c.isprintable() and ord(c) >= 32 else " " for c in raw).split())
    return cleaned[:MAX_TITLE].strip() or default


def auto_title(text: str) -> str:
    """Short label from a tab's first message (first non-empty line, up to AUTO_TITLE_MAX chars)."""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    cleaned = clean_title(line, "")
    if not cleaned:
        return ""
    if len(cleaned) <= AUTO_TITLE_MAX:
        return cleaned
    cut = cleaned[: AUTO_TITLE_MAX - 1].rstrip()
    if " " in cut and len(cut) > 10:
        cut = cut.rsplit(" ", 1)[0].rstrip() or cut
    return cut + "…"


def registry_path() -> Path:
    return paths.state_path("chat-tabs.json")


def lock_path() -> Path:
    return paths.state_path("chat-tabs.lock")


def mac_dir(tab_id: str) -> Path:
    if not valid_id(tab_id):
        raise ValueError(f"invalid tab id: {tab_id!r}")
    return paths.state_path("chat" if tab_id == MAIN_ID else f"chat-{tab_id}")


def phone_dir(tab_id: str) -> Path:
    if not valid_id(tab_id):
        raise ValueError(f"invalid tab id: {tab_id!r}")
    return paths.state_path("chat-phone" if tab_id == MAIN_ID else f"chat-phone-{tab_id}")


def _default_doc(now: int | None = None) -> dict[str, Any]:
    ts = int(time.time()) if now is None else now
    return {"next": 1, "tabs": [{"id": MAIN_ID, "title": DEFAULT_TITLE, "created": ts, "updated": ts}], "selected": MAIN_ID, "select_seq": 0}


def _whole(doc: Any) -> bool:
    if not isinstance(doc, dict):
        return False
    nxt, tabs = doc.get("next"), doc.get("tabs")
    if type(nxt) is not int or nxt < 1 or not isinstance(tabs, list) or not (1 <= len(tabs) <= MAX_TABS):
        return False
    seen: set[str] = set()
    for t in tabs:
        if not isinstance(t, dict) or not valid_id(t.get("id")) or t["id"] in seen:
            return False
        if not isinstance(t.get("title"), str) or not t["title"].strip():
            return False
        if type(t.get("created")) not in (int, float) or type(t.get("updated")) not in (int, float):
            return False
        if "auto" in t and not isinstance(t["auto"], bool):
            return False
        seen.add(t["id"])
    sel, seq = doc.get("selected"), doc.get("select_seq")
    if sel is not None and (not valid_id(sel) or sel not in seen):
        return False
    return seq is None or (type(seq) is int and seq >= 0)


def _read_unlocked(f: Path) -> dict[str, Any]:
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_doc()
    except ValueError:
        doc = None
    if not _whole(doc):
        state_io.set_aside(f, _whole)
        return _default_doc()
    assert isinstance(doc, dict)
    doc.setdefault("selected", str(doc["tabs"][0]["id"]))
    doc.setdefault("select_seq", 0)
    return doc


@contextlib.contextmanager
def _store(*, write: bool = False) -> Iterator[dict[str, Any]]:
    paths.ensure_home()
    f = registry_path()
    with state_io.file_lock(lock_path()):
        doc = _read_unlocked(f)
        before = json.dumps(doc, sort_keys=True)
        yield doc
        if write:
            after = json.dumps(doc, sort_keys=True)
            if after != before or not f.exists():
                state_io.write_private_atomic(f, json.dumps(doc))


def _public_tabs(tabs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"id": t["id"], "title": t["title"], "created": t["created"], "updated": t["updated"]} for t in tabs]


def load() -> list[dict[str, Any]]:
    """Current host tabs in order (always at least one)."""
    f = registry_path()
    if not f.exists():
        return _public_tabs(_default_doc()["tabs"])
    with _store(write=False) as doc:
        return _public_tabs(doc["tabs"])


def selection() -> tuple[str, int]:
    """`(selected_tab_id, select_seq)` reflecting Chief's latest tab selection on this host."""
    f = registry_path()
    if not f.exists():
        return MAIN_ID, 0
    with _store(write=False) as doc:
        return str(doc.get("selected") or doc["tabs"][0]["id"]), int(doc.get("select_seq") or 0)


def has_tab(tab_id: str) -> bool:
    return valid_id(tab_id) and any(t["id"] == tab_id for t in load())


def resolve(tab_id: str | None) -> tuple[str, list[dict[str, Any]]]:
    """Return `(resolved_id, tabs)`. Raises ValueError if `tab_id` is non-None with invalid syntax."""
    if tab_id is not None and not valid_id(tab_id):
        raise ValueError("Unknown tab id.")
    tabs = load()
    if tab_id is not None and any(t["id"] == tab_id for t in tabs):
        return tab_id, tabs
    return str(tabs[0]["id"]), tabs


def _notify(tabs: list[dict[str, Any]], *, selected: tuple[str, int] | None = None) -> None:
    payload: dict[str, Any] = {"chat_tabs": tabs}
    if selected is not None:
        payload["chat_tab_select"] = {"id": selected[0], "seq": selected[1]}
    with contextlib.suppress(OSError):
        greenlight.outbox(payload)


def add(title: str | None = None, *, select: bool = False) -> dict[str, Any]:
    """Create a new shared tab on this host. With `select=True`, also switch Mac & iPhone to it."""
    now = int(time.time())
    sel_event: tuple[str, int] | None = None
    with _store(write=True) as doc:
        if len(doc["tabs"]) >= MAX_TABS:
            return {"ok": False, "error": f"You can have up to {MAX_TABS} chat tabs."}
        used = {t["id"] for t in doc["tabs"]}
        nxt = doc["next"]
        while f"tab-{nxt}" in used:
            nxt += 1
        tid = f"tab-{nxt}"
        doc["next"] = nxt + 1
        label = clean_title(title, "")
        tab: dict[str, Any] = {
            "id": tid,
            "title": label or default_title_for(tid),
            "created": now,
            "updated": now,
        }
        doc["tabs"].append(tab)
        if select:
            seq = int(doc.get("select_seq") or 0) + 1
            doc["selected"], doc["select_seq"] = tid, seq
            sel_event = (tid, seq)
        out_tabs = _public_tabs(doc["tabs"])
        out_tab = _public_tabs([tab])[0]
        cur_sel, cur_seq = str(doc.get("selected") or out_tabs[0]["id"]), int(doc.get("select_seq") or 0)
    _notify(out_tabs, selected=sel_event)
    return {"ok": True, "tab": out_tab, "tabs": out_tabs, "selected": cur_sel, "select_seq": cur_seq}


def select(tab_id: str) -> dict[str, Any]:
    """Select an existing tab as the active tab on Mac and iPhone (and live chat)."""
    if not valid_id(tab_id):
        return {"ok": False, "error": "Unknown tab id."}
    with _store(write=True) as doc:
        if not any(t["id"] == tab_id for t in doc["tabs"]):
            return {"ok": False, "error": "That tab does not exist.", "gone": True, "tabs": _public_tabs(doc["tabs"])}
        seq = int(doc.get("select_seq") or 0) + 1
        doc["selected"], doc["select_seq"] = tab_id, seq
        out_tabs = _public_tabs(doc["tabs"])
    _notify(out_tabs, selected=(tab_id, seq))
    return {"ok": True, "selected": tab_id, "select_seq": seq, "tabs": out_tabs}


def _is_self_chat_dir(folder: Path) -> bool:
    cur = os.environ.get("GREENLIGHT_CHAT_DIR") or ""
    if not cur:
        return False
    try:
        return os.path.realpath(cur) == os.path.realpath(str(folder))
    except OSError:
        return False


def _defer_self_cleanup(folder: Path, *, remove_dir: bool) -> None:
    """When Chief closes its own active tab mid-turn, wait for its turn process to exit before removing its folder."""
    for name in ("thread.json", "thread.lock"):
        with contextlib.suppress(OSError):
            (folder / name).unlink()
    if not remove_dir:
        return
    ppid = os.getppid()
    script = (
        "import os, shutil, sys, time\n"
        "ppid, folder = int(sys.argv[1]), sys.argv[2]\n"
        "end = time.monotonic() + 15\n"
        "while time.monotonic() < end:\n"
        "    try:\n"
        "        os.kill(ppid, 0)\n"
        "    except OSError:\n"
        "        break\n"
        "    time.sleep(0.1)\n"
        "shutil.rmtree(folder, ignore_errors=True)\n"
    )
    with contextlib.suppress(OSError):
        subprocess.Popen([sys.executable, "-c", script, str(ppid), str(folder)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _cleanup_dir(folder: Path, *, remove_dir: bool) -> None:
    if not folder.exists():
        return
    if _is_self_chat_dir(folder):
        _defer_self_cleanup(folder, remove_dir=remove_dir)
        return
    env = {k: v for k, v in os.environ.items() if k != "GREENLIGHT_ONLY"} | {"CHAT_DIR": str(folder)}
    for cmd in ("stop", "new"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run([sys.executable, str(CHAT), cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, env=env, timeout=CLEANUP_SECS, check=False)
    if remove_dir:
        shutil.rmtree(folder, ignore_errors=True)
    else:
        for name in ("thread.json", "thread.lock"):
            with contextlib.suppress(OSError):
                (folder / name).unlink()


def close(tab_id: str) -> dict[str, Any]:
    """Close a tab and stop/remove its conversations on this host. Refuses to close the last tab."""
    if not valid_id(tab_id):
        return {"ok": False, "error": "Unknown tab id."}
    sel_event: tuple[str, int] | None = None
    with _store(write=True) as doc:
        idx = next((i for i, t in enumerate(doc["tabs"]) if t["id"] == tab_id), None)
        if idx is None:
            return {"ok": False, "error": "That tab was already closed.", "gone": True, "tabs": _public_tabs(doc["tabs"])}
        if len(doc["tabs"]) <= 1:
            return {"ok": False, "error": "You can't close the last tab.", "tabs": _public_tabs(doc["tabs"])}
        doc["tabs"] = [t for t in doc["tabs"] if t["id"] != tab_id]
        fallback = str(doc["tabs"][max(0, idx - 1)]["id"])
        if doc.get("selected") == tab_id or _is_self_chat_dir(mac_dir(tab_id)) or _is_self_chat_dir(phone_dir(tab_id)):
            seq = int(doc.get("select_seq") or 0) + 1
            doc["selected"], doc["select_seq"] = fallback, seq
            sel_event = (fallback, seq)
        out_tabs = _public_tabs(doc["tabs"])
        cur_sel, cur_seq = str(doc.get("selected") or out_tabs[0]["id"]), int(doc.get("select_seq") or 0)
    remove_dir = tab_id != MAIN_ID
    _cleanup_dir(mac_dir(tab_id), remove_dir=remove_dir)
    _cleanup_dir(phone_dir(tab_id), remove_dir=remove_dir)
    _notify(out_tabs, selected=sel_event)
    return {"ok": True, "tabs": out_tabs, "selected": cur_sel, "select_seq": cur_seq}


def rename(tab_id: str, title: str, *, auto: bool = False) -> dict[str, Any]:
    """Rename an existing tab. With `auto=True`, only fills a non-main tab still wearing its default title."""
    if not valid_id(tab_id):
        return {"ok": False, "error": "Unknown tab id."}
    label = auto_title(title) if auto else clean_title(title, "")
    if not label:
        return {"ok": False, "error": "Tab title can't be empty."}
    changed = False
    with _store(write=True) as doc:
        tab = next((t for t in doc["tabs"] if t["id"] == tab_id), None)
        if tab is None:
            return {"ok": False, "error": "That tab was already closed.", "gone": True, "tabs": _public_tabs(doc["tabs"])}
        if auto:
            if tab_id == MAIN_ID or tab["title"] != default_title_for(tab_id):
                return {"ok": True, "tabs": _public_tabs(doc["tabs"])}
            tab["title"] = label
            tab["auto"] = True
            tab["updated"] = int(time.time())
            changed = True
        elif tab["title"] != label or tab.get("auto"):
            tab["title"] = label
            tab.pop("auto", None)
            tab["updated"] = int(time.time())
            changed = True
        out_tabs = _public_tabs(doc["tabs"])
    if changed:
        _notify(out_tabs)
    return {"ok": True, "tabs": out_tabs}


def reset_auto_title(tab_id: str) -> None:
    """On Clear / Start over, restore an auto-generated title back to the tab's default label."""
    if not valid_id(tab_id) or tab_id == MAIN_ID:
        return
    changed = False
    out_tabs: list[dict[str, Any]] = []
    with _store(write=True) as doc:
        tab = next((t for t in doc["tabs"] if t["id"] == tab_id), None)
        if tab and tab.get("auto"):
            tab["title"] = default_title_for(tab_id)
            tab.pop("auto", None)
            tab["updated"] = int(time.time())
            changed = True
            out_tabs = _public_tabs(doc["tabs"])
    if changed:
        _notify(out_tabs)


def main(argv: list[str]) -> int:
    if argv == ["list"]:
        sel, seq = selection()
        print(json.dumps({"tabs": load(), "selected": sel, "select_seq": seq}))
        return 0
    if argv and argv[0] == "add":
        title = None
        do_select = False
        i = 1
        while i < len(argv):
            if argv[i] == "--title" and i + 1 < len(argv):
                title = argv[i + 1]
                i += 2
            elif argv[i] == "--select":
                do_select = True
                i += 1
            else:
                i += 1
        res = add(title=title, select=do_select)
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    if len(argv) == 2 and argv[0] == "close":
        res = close(argv[1])
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    if len(argv) == 2 and argv[0] == "select":
        res = select(argv[1])
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    if len(argv) >= 3 and argv[0] in ("rename", "auto-title"):
        res = rename(argv[1], " ".join(argv[2:]), auto=argv[0] == "auto-title")
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    print(__doc__, file=sys.stderr)
    return 0 if argv in (["-h"], ["--help"]) else 2


if __name__ == "__main__":
    diag.install("chat_tabs")
    sys.exit(main(sys.argv[1:]))
